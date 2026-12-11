"""Onboarding orchestration: clone → scan → agent proposal → gates → freeze."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import time
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.artifacts import ArtifactStore
from benchy.config import Settings
from benchy.domain import AgentRun, HarnessRecord, Proposal, SourceRepo
from benchy.errors import Conflict, NotFound, PolicyError, ValidationError
from benchy.execution.factory import GroupManager
from benchy.fake_model import FakeModel
from benchy.gate_diagnostics import INFRA, classify_gate_report
from benchy.harness_budget import budget_from_manifest
from benchy.hashing import hash_tree, sha256_json
from benchy.ids import new_id
from benchy.onboarding.agent import AgentOutcome, AgentSpec, OnboardingAgent
from benchy.onboarding.assistant import (
    SetupAssistant,
    redact_secrets,
    resolve_setup_assistant,
)
from benchy.onboarding.classify import decide
from benchy.onboarding.gates import GateOutcome, HarnessGateRunner
from benchy.onboarding.scanner import detect_license, scan
from benchy.states import AgentRunStatus, ManifestStatus
from benchy.store import Store


def status_for_gate_report(gate_report: dict[str, Any], *, passed: bool) -> ManifestStatus:
    """The manifest status a gate outcome justifies.

    A failure whose every independent check died of an infrastructure signature
    (`exit 137`, a vanished container, an unreachable daemon) says nothing
    about the manifest, so the record stays `proposed` and a later probe still
    has to decide. Only a manifest-shaped failure rejects the manifest.
    """
    if passed:
        return ManifestStatus.GATED
    if classify_gate_report(gate_report) == INFRA:
        return ManifestStatus.PROPOSED
    return ManifestStatus.REJECTED


def classify_out_of_loop_exit(
    *,
    outcome: AgentOutcome,
    gate_report: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    """E2c §2.3: a gate-level assistant-fallback exit still carries one code.

    When the setup assistant falls back, the record's manifest is the
    deterministic baseline and the gates run here — once — **outside** the repair
    loop, so ``decide()`` never ran and the refusal was recorded with
    ``classification: {}`` although its gate evidence was real. §2.3 allows no
    uncoded non-frozen exit on this path, so the table decides the bucket from
    that evidence.

    No repairer exists here — the assistant *is* what fell back — so the attempt
    bound for this exit is one run (``max_attempts=1``): a repairable signature
    takes the table's own exhaustion arm instead of a decision that implies a
    repair will follow, and ``attempts_used``/``stop_reason`` keep that visible
    in the evidence rather than letting the code claim attempts it never spent.

    The deterministic scanner's own exit (no assistant configured) is not
    classified here: it never promised a repair loop, and E1b's schema documents
    ``{}`` for it.
    """
    assistant = (outcome.report or {}).get("assistant") or {}
    fallback = str(assistant.get("fallback") or "")
    if (
        not fallback
        or str(gate_report.get("verdict") or "") == "pass"
        # #175: a run whose every independent failure is infra leaves the record
        # `proposed` — it is not a disposition yet, so there is no code to emit;
        # the later probe decides. The table has no INFRA row for `exit 137`.
        or classify_gate_report(gate_report) == INFRA
    ):
        return {}
    failures = [
        {
            "gate": str(check.get("id") or check.get("gate_id") or ""),
            "detail": str(check.get("detail") or ""),
        }
        for check in gate_report.get("checks") or []
        if str(check.get("status") or "") != "pass" and bool(check.get("required", True))
    ]
    if not failures:
        return {}
    attempts_used = len((outcome.report or {}).get("gate_attempts") or [])
    decision = decide(
        failures,
        budget=budget_from_manifest(manifest).to_dict(),
        attempt=attempts_used,
        writes=0,
        max_attempts=1,
    )
    classification = decision.as_dict()
    classification["evidence"] = {
        **classification["evidence"],
        "last_failing_gates": [
            {"name": failure["gate"], "detail": redact_secrets(failure["detail"])[:600]}
            for failure in failures
        ],
        "attempts_used": attempts_used,
        "stop_reason": "assistant_fallback",
        "fallback": redact_secrets(fallback)[:600],
    }
    return classification


class OnboardingService:
    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        artifacts: ArtifactStore,
        groups: GroupManager,
        fake_model: Optional[FakeModel],
        runtime: str | None = None,
    ):
        self.settings = settings
        self.store = store
        self.artifacts = artifacts
        self.groups = groups
        self.fake_model = fake_model
        self.runtime = runtime or settings.runtime

    # -- source -----------------------------------------------------------

    def resolve_source(
        self,
        *,
        project_id: str,
        repo_url: str,
        commit: str = "",
        subdir: str = ".",
        on_phase: Optional[Callable[[str, str], None]] = None,
    ) -> SourceRepo:
        self.store.get_project(project_id)
        repo_url = repo_url.strip()
        if not repo_url:
            raise ValidationError("repo_url is required", fields={"repo_url": "empty"})

        def phase(name: str, detail: str) -> None:
            # Progress is best-effort: a failing callback must never break a
            # clone or silently change the resolved commit.
            if on_phase is None:
                return
            try:
                on_phase(name, detail)
            except Exception:
                pass

        phase("resolving", f"resolving {repo_url} at {commit or 'HEAD'}")
        if repo_url.startswith("fixture://"):
            from benchy.benchmarks import fixture_source

            source = fixture_source(self.settings, project_id)
            source.subdir = subdir or "."
            return self.store.save_source(source)

        local: Optional[Path] = None
        if repo_url.startswith("file://"):
            local = Path(repo_url[len("file://") :]).expanduser()
        elif repo_url.startswith(("/", "./", "../")):
            local = Path(repo_url).expanduser()
        if local is not None:
            if not local.exists():
                raise ValidationError(f"local repository does not exist: {local}")
            resolved_commit = self._resolve_local_commit(local, commit)
            tree = hash_tree(local)
            source = SourceRepo(
                source_id=new_id("src"),
                project_id=project_id,
                repo_url=repo_url,
                commit=resolved_commit,
                subdir=subdir or ".",
                license=detect_license(local),
                tree_hash=tree,
                local_path=str(local.resolve()),
            )
            return self.store.save_source(source)

        if not re.match(r"^https://", repo_url):
            raise PolicyError("only HTTPS repository URLs or fixture/local paths are supported")
        phase("resolving", f"resolving {repo_url} at {commit or 'HEAD'}")
        resolved = self._resolve_remote_commit(repo_url, commit)
        cache_key = sha256_json({"url": repo_url, "commit": resolved})[:20]
        destination = self.settings.repos_dir / cache_key
        if destination.exists():
            phase("cloning", f"checking out cached clone at {resolved}")
        else:
            phase("cloning", f"cloning {repo_url} at {resolved}")
        if not destination.exists():
            destination.parent.mkdir(parents=True, exist_ok=True)
            proc = subprocess.run(
                ["git", "clone", "--quiet", repo_url, str(destination)],
                capture_output=True,
                text=True,
                timeout=600,
                check=False,
            )
            if proc.returncode != 0:
                raise ValidationError(
                    f"repository clone failed: {proc.stderr.strip()[-1000:]}",
                    fields={"repo_url": "unreachable or private"},
                )
        checkout = subprocess.run(
            ["git", "checkout", "--quiet", "--detach", resolved],
            cwd=destination,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if checkout.returncode != 0:
            raise ValidationError(
                f"commit {resolved} is not present in the repository: {checkout.stderr[-500:]}",
                fields={"commit": "not found"},
            )
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=destination,
            capture_output=True,
            text=True,
            check=False,
        )
        if head.returncode != 0 or head.stdout.strip() != resolved:
            raise ValidationError(
                "the clone did not resolve to the requested commit",
                fields={"commit": resolved},
            )
        source = SourceRepo(
            source_id=new_id("src"),
            project_id=project_id,
            repo_url=repo_url,
            commit=resolved,
            subdir=subdir or ".",
            license=detect_license(destination),
            tree_hash=hash_tree(destination),
            local_path=str(destination),
        )
        return self.store.save_source(source)

    def _resolve_local_commit(self, path: Path, commit: str) -> str:
        if commit and re.fullmatch(r"[0-9a-f]{40}", commit):
            proc = subprocess.run(
                ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
                cwd=path,
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode != 0:
                raise ValidationError(f"commit {commit} not found in local repository")
            return commit
        proc = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=path, capture_output=True, text=True, check=False
        )
        if proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", proc.stdout.strip()):
            raise ValidationError("local repository must be a git checkout with a 40-hex HEAD")
        return proc.stdout.strip()

    def _resolve_remote_commit(self, repo_url: str, commit: str) -> str:
        ref = ""
        if commit:
            if re.fullmatch(r"[0-9a-f]{40}", commit):
                return commit
            ref = f"refs/heads/{commit}"
        proc = subprocess.run(
            ["git", "ls-remote", repo_url] + ([ref] if ref else ["HEAD"]),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            raise ValidationError(
                f"could not reach repository: {proc.stderr.strip()[-500:]}",
                fields={"repo_url": "unreachable"},
            )
        for line in proc.stdout.splitlines():
            sha, _, name = line.partition("\t")
            if re.fullmatch(r"[0-9a-f]{40}", sha):
                return sha
        raise ValidationError(
            f"commit/branch not found: {commit or 'HEAD'}", fields={"commit": "not found"}
        )

    # -- scan / gates -----------------------------------------------------

    def start_scan(
        self,
        *,
        source_id: str,
        benchmark_family: str = "terminal-bench",
        hints: Optional[dict[str, Any]] = None,
        agent_spec: Optional[AgentSpec] = None,
        assistant: Optional[str | SetupAssistant] = None,
        assistant_options: Optional[dict[str, Any]] = None,
    ) -> tuple[AgentRun, HarnessRecord]:
        source = self.store.get_source(source_id)
        source_path = Path(source.local_path)
        if not source_path.exists():
            raise ValidationError(f"source checkout is missing: {source_path}")
        scan_root = source_path / source.subdir if source.subdir not in {"", "."} else source_path
        if not scan_root.exists():
            raise ValidationError(f"source subdirectory does not exist: {scan_root}")
        hints = dict(hints or {})
        benchmark_family = str(hints.get("benchmark_family") or benchmark_family or "terminal-bench")
        options = dict(assistant_options or {})
        options.update(dict(hints.get("assistant_options") or {}))
        for hint_key, option_key in (
            ("assistant_command", "command"),
            ("assistant_model", "model"),
            ("assistant_base_url", "base_url"),
            ("assistant_endpoint_id", "endpoint_id"),
            ("assistant_version", "pinned_version"),
            ("assistant_home", "home"),
            ("assistant_timeout", "timeout_s"),
        ):
            if hints.get(hint_key) not in (None, "") and option_key not in options:
                options[option_key] = hints[hint_key]
        selection = assistant if assistant is not None else hints.get("assistant")
        setup_assistant, assistant_info = resolve_setup_assistant(
            selection,
            settings=self.settings,
            store=self.store,
            project_id=source.project_id,
            options=options,
        )
        selected_harness_family = str(hints.get("harness_family") or "")
        agent_run = AgentRun(
            agent_run_id=new_id("agent"),
            project_id=source.project_id,
            kind="onboarding",
            status=AgentRunStatus.RUNNING,
            spec_name=(agent_spec or AgentSpec()).name,
            spec_version=(agent_spec or AgentSpec()).version,
            model=str(assistant_info.get("label") or "deterministic-scanner"),
        )
        self.store.save_agent_run(agent_run)
        started = time.time()
        # Explore a disposable copy, never the original checkout. The probe has
        # no secrets, no control-plane credentials, and is deleted afterwards.
        probe_root = self.settings.home / "probes" / agent_run.agent_run_id
        probe_repo = probe_root / "repo"
        try:
            if probe_repo.exists():
                shutil.rmtree(probe_repo)
            shutil.copytree(
                scan_root,
                probe_repo,
                ignore=shutil.ignore_patterns(
                    ".git", "__pycache__", "*.pyc", "node_modules", ".venv", "venv",
                    ".env", ".env.*", "*.pem", "*.key", "id_rsa*", ".aws",
                ),
            )
            inventory = scan(probe_repo, repo_url=source.repo_url)
            gate_runner = None
            if setup_assistant is not None:
                gate_runner = lambda manifest: self._run_gates(source, manifest)  # noqa: E731
            agent = OnboardingAgent(
                inventory=inventory,
                source={
                    "repo_url": source.repo_url,
                    "commit": source.commit,
                    "subdir": source.subdir,
                    "license": source.license,
                },
                spec=agent_spec,
                benchmark_family=benchmark_family,
                harness_family=selected_harness_family,
                assistant=setup_assistant,
                assistant_info=assistant_info,
                probe_root=probe_root,
                gate_runner=gate_runner,
                artifacts=self.artifacts,
            )
            outcome = agent.run()
        finally:
            shutil.rmtree(probe_root, ignore_errors=True)
        agent_run.steps = outcome.steps
        agent_run.status = outcome.status
        agent_run.error = outcome.error
        agent_run.prompt_tokens = outcome.prompt_tokens
        agent_run.completion_tokens = outcome.completion_tokens
        agent_run.cost_usd = outcome.cost_usd
        agent_run.finished_at = time.time()
        assistant_report = dict(outcome.report.get("assistant") or assistant_info)
        if assistant_report.get("label"):
            agent_run.model = str(assistant_report["label"])
        trace = {
            "spec": (agent_spec or AgentSpec()).to_dict(),
            "inventory": inventory.to_dict(),
            "steps": [step.to_dict() for step in outcome.steps],
            "report": outcome.report,
            "assistant": assistant_report,
            "rules": outcome.report.get("rules") or {},
            "gate_attempts": outcome.report.get("gate_attempts") or [],
            "status": outcome.status.value,
        }
        trace_artifact = self.artifacts.put_json(trace, f"agent/{agent_run.agent_run_id}/trace.json")
        agent_run.trace_sha = trace_artifact.sha256
        proposal = outcome.proposal
        if proposal is not None:
            proposal.agent_run_id = agent_run.agent_run_id
            self.store.save_proposal(proposal)
            agent_run.proposal_id = proposal.proposal_id
        self.store.save_agent_run(agent_run)

        if outcome.status is AgentRunStatus.BLOCKED and proposal and proposal.payload.get("unsupported"):
            record = self._unsupported_record(source, proposal, outcome)
            self.store.save_harness(record)
            return agent_run, record
        if proposal is None:
            record = self._failed_record(source, outcome, agent_run)
            self.store.save_harness(record)
            return agent_run, record

        manifest = dict(proposal.payload.get("manifest") or {})
        gate_outcome = outcome.gate_outcome
        if gate_outcome is None:
            gate_outcome = self._run_gates(source, manifest)
        record = self._record_from_gates(
            source=source,
            manifest=manifest,
            outcome=outcome,
            gates=gate_outcome,
            agent_run=agent_run,
            benchmark_family=benchmark_family,
        )
        self.store.save_harness(record)
        # The saved record, not the one just built: a same-content re-probe is
        # sealed behind the gated row it must not rewrite.
        return agent_run, self.store.get_harness(record.manifest_id)

    def _run_gates(self, source: SourceRepo, manifest: dict[str, Any]) -> GateOutcome:
        runtime = self.runtime
        if runtime == "simulated":
            runtime = "process"
        runner = HarnessGateRunner(
            settings=self.settings,
            groups=self.groups,
            artifacts=self.artifacts,
            fake_model=self.fake_model,
            runtime=runtime or "auto",
        )
        return runner.run(source, manifest)

    def _record_from_gates(
        self,
        *,
        source: SourceRepo,
        manifest: dict[str, Any],
        outcome: AgentOutcome,
        gates: GateOutcome,
        agent_run: AgentRun,
        benchmark_family: str,
    ) -> HarnessRecord:
        manifest = dict(manifest)
        from evalops.contracts.harness import HarnessManifest

        try:
            canonical = HarnessManifest.from_dict(manifest)
            manifest = canonical.to_dict()
        except Exception:
            pass
        manifest_id = str(manifest.get("manifest_id") or new_id("harn"))
        gate_report = gates.to_report(manifest_id)
        # E2c: the repair loop's verdict classification rides in the existing
        # gate report object (no new bundle field); every non-frozen exit needs
        # exactly one reason code. A gate run that happened outside the loop (the
        # assistant fell back to the baseline) has no report classification yet,
        # so the table decides from the evidence this run just produced.
        classification = (outcome.report or {}).get("classification")
        if not classification:
            classification = classify_out_of_loop_exit(
                outcome=outcome, gate_report=gate_report, manifest=manifest
            )
        if isinstance(classification, dict) and classification:
            gate_report = dict(gate_report)
            gate_report["classification"] = dict(classification)
        # master's #175: an all-infra failure leaves the record `proposed` so a
        # later probe still decides; only a manifest-shaped failure rejects.
        status = status_for_gate_report(gate_report, passed=gates.passed)
        confidence = float((outcome.proposal.confidence if outcome.proposal else 0.0) or 0.0)
        if status is ManifestStatus.REJECTED:
            # Only a manifest-shaped failure is evidence against the proposal.
            confidence = min(confidence, 0.5)
        report_md = self._report_md(
            source=source,
            manifest=manifest,
            gates=gates,
            confidence=confidence,
            unresolved=outcome.proposal.unresolved if outcome.proposal else [],
            rationale=str((outcome.proposal.payload if outcome.proposal else {}).get("rationale", "")),
            assistant=(outcome.report or {}).get("assistant") or {},
            comparison=(outcome.report or {}).get("comparison") or {},
            gate_attempts=(outcome.report or {}).get("gate_attempts") or [],
        )
        return HarnessRecord(
            manifest_id=manifest_id,
            project_id=source.project_id,
            source_id=source.source_id,
            status=status,
            name=str(manifest.get("name") or "harness"),
            version=str(manifest.get("version") or "0.0.0"),
            content_hash=self._content_hash(manifest),
            manifest=manifest,
            gate_report=gate_report,
            confidence=confidence,
            unresolved=list(outcome.proposal.unresolved if outcome.proposal else []),
            report_md=report_md,
            engine=self._engine_name(gates),
        )

    def _unsupported_record(
        self, source: SourceRepo, proposal: Proposal, outcome: AgentOutcome
    ) -> HarnessRecord:
        reason = str(proposal.payload.get("reason") or "harness has no headless mode")
        manifest_id = f"harn_{sha256_json({'source': source.source_id, 'reason': reason})[:12]}"
        report_md = self._report_md(
            source=source,
            manifest={"name": source.repo_url.rsplit("/", 1)[-1], "status": "unsupported"},
            gates=None,
            confidence=0.0,
            unresolved=[reason],
            rationale="Cline is a GUI-first extension; Benchy does not automate a GUI.",
            assistant=(outcome.report or {}).get("assistant") or {},
            comparison=(outcome.report or {}).get("comparison") or {},
        )
        return HarnessRecord(
            manifest_id=manifest_id,
            project_id=source.project_id,
            source_id=source.source_id,
            status=ManifestStatus.UNSUPPORTED,
            name=source.repo_url.rsplit("/", 1)[-1],
            version="0.0.0",
            content_hash="",
            manifest={"unsupported": True, "reason": reason},
            gate_report=None,
            confidence=0.0,
            unresolved=[reason],
            report_md=report_md,
            engine="none",
            unsupported_reason=reason,
        )

    def _failed_record(
        self, source: SourceRepo, outcome: AgentOutcome, agent_run: AgentRun
    ) -> HarnessRecord:
        manifest_id = new_id("harn")
        report_md = self._report_md(
            source=source,
            manifest={},
            gates=None,
            confidence=0.0,
            unresolved=[outcome.error or "onboarding agent failed"],
            rationale="onboarding did not produce a manifest",
            assistant=(outcome.report or {}).get("assistant") or {},
            comparison=(outcome.report or {}).get("comparison") or {},
        )
        return HarnessRecord(
            manifest_id=manifest_id,
            project_id=source.project_id,
            source_id=source.source_id,
            status=ManifestStatus.REJECTED,
            name=source.repo_url.rsplit("/", 1)[-1],
            version="0.0.0",
            content_hash="",
            manifest={},
            confidence=0.0,
            unresolved=[outcome.error or "onboarding failed"],
            report_md=report_md,
            engine="none",
            unsupported_reason=outcome.error,
        )

    def _engine_name(self, gates: GateOutcome) -> str:
        return "docker" if getattr(self.groups, "driver", "") == "docker" else "process"

    @staticmethod
    def _content_hash(manifest: dict[str, Any]) -> str:
        from evalops.contracts.harness import HarnessManifest
        from benchy.hashing import sha256_json

        try:
            canonical = HarnessManifest.from_dict(manifest)
            return sha256_json(canonical.identity_payload())
        except Exception:
            return sha256_json(manifest)

    # -- freeze / retry ---------------------------------------------------

    def freeze(self, harness_id: str) -> HarnessRecord:
        record = self.store.get_harness(harness_id)
        if record.status is ManifestStatus.FROZEN:
            return record
        if record.status is not ManifestStatus.GATED:
            raise Conflict(
                f"harness is {record.status.value}; only a gated manifest can be frozen"
            )
        if not record.gate_report:
            raise Conflict("harness has no gate report")
        from evalops.contracts.harness import HarnessGateReport, HarnessManifest

        try:
            manifest = HarnessManifest.from_dict(record.manifest)
            report = HarnessGateReport.from_dict(record.gate_report)
            frozen = manifest.freeze(report)
        except Exception as exc:
            raise ValidationError(f"manifest cannot freeze: {exc}") from exc
        record.status = ManifestStatus.FROZEN
        record.manifest = frozen.to_dict()
        record.content_hash = frozen.content_hash
        record.frozen_at = time.time()
        record.manifest_id = frozen.manifest_id
        record.report_md = record.report_md + "\n\n**Frozen:** `" + frozen.content_hash + "`\n"
        return self.store.save_harness(record)

    def retry_gates(
        self, harness_id: str, *, manifest_override: Optional[dict[str, Any]] = None
    ) -> HarnessRecord:
        record = self.store.get_harness(harness_id)
        if record.status is ManifestStatus.FROZEN:
            raise Conflict("a frozen manifest is immutable; supersede it with a new scan")
        source = self.store.get_source(record.source_id)
        manifest = dict(record.manifest)
        if manifest_override:
            from evalops.contracts.harness import HarnessManifest

            try:
                canonical = HarnessManifest.from_dict(manifest_override)
            except Exception as exc:
                raise ValidationError(f"edited manifest is invalid: {exc}") from exc
            manifest = canonical.to_dict()
        gates = self._run_gates(source, manifest)
        old_id = record.manifest_id
        new_id = str(manifest.get("manifest_id") or old_id)
        record.manifest = manifest
        record.manifest_id = new_id
        record.gate_report = gates.to_report(new_id)
        record.status = status_for_gate_report(record.gate_report, passed=gates.passed)
        record.content_hash = self._content_hash(manifest)
        record.report_md = self._report_md(
            source=source,
            manifest=manifest,
            gates=gates,
            confidence=record.confidence,
            unresolved=record.unresolved,
            rationale="gates re-run after a manual edit",
        )
        if gates.passed:
            record.unresolved = []
        saved = self.store.save_harness(record)
        if new_id != old_id:
            self.store.delete_harness(old_id)
        return saved

    # -- report -----------------------------------------------------------

    def _report_md(
        self,
        *,
        source: SourceRepo,
        manifest: dict[str, Any],
        gates: Optional[GateOutcome],
        confidence: float,
        unresolved: list[str],
        rationale: str,
        assistant: Optional[dict[str, Any]] = None,
        comparison: Optional[dict[str, Any]] = None,
        gate_attempts: Optional[list[dict[str, Any]]] = None,
    ) -> str:
        assistant = dict(assistant or {})
        comparison = dict(comparison or {})
        selected = str(assistant.get("selected") or "")
        lines = [
            "# Onboarding report",
            "",
            f"- Repository: `{source.repo_url}`",
            f"- Commit: `{source.commit}`",
            f"- Subdirectory: `{source.subdir}`",
            f"- License: {source.license or 'unknown'}",
            f"- Tree hash: `{source.tree_hash}`",
            f"- Setup assistant: `{assistant.get('label') or assistant.get('kind') or 'deterministic-scanner'}`",
        ]
        if selected:
            lines.append(f"- Assistant selection: `{selected}`")
        if assistant.get("used"):
            lines.append(f"- Assistant attempts: {int(assistant.get('attempts') or 0)}")
        if assistant.get("fallback"):
            lines.append(f"- Assistant fallback: {assistant['fallback']}")
        elif assistant.get("reason") and selected not in {"", "deterministic"}:
            lines.append(f"- Assistant unavailable: {assistant['reason']}")
        if comparison:
            same = comparison.get("same_as_baseline")
            if same is True:
                lines.append("- Assistant proposal vs deterministic baseline: identical")
            elif same is False:
                changed = ", ".join(comparison.get("changed_fields") or []) or "manifest fields"
                lines.append(f"- Assistant proposal vs deterministic baseline: differs ({changed})")
        if gate_attempts:
            lines.append(f"- Gate-repair iterations: {len(gate_attempts)}")
        lines.extend(
            [
                "",
                "## Proposed manifest",
                "",
                "```json",
                json.dumps(manifest, indent=2, sort_keys=True)[:12000],
                "```",
                "",
                "## Gates",
                "",
            ]
        )
        if gates is None:
            lines.append("_No gate run: the harness is unsupported or onboarding failed._")
        else:
            lines.append("| gate | required | status | detail |")
            lines.append("|---|---|---|---|")
            for check in gates.checks:
                lines.append(
                    f"| {check.gate_id} | {'yes' if check.required else 'no'} | "
                    f"{check.status} | {str(check.detail).replace('|', '/')[:300]} |"
                )
        lines.extend(
            [
                "",
                "## Confidence and open questions",
                "",
                f"- Confidence: **{confidence:.0%}**",
                f"- Rationale: {rationale or 'n/a'}",
            ]
        )
        for item in unresolved:
            lines.append(f"- Unresolved: {item}")
        lines.extend(
            [
                "",
                "## Next action",
                "",
                "Review the manifest and gate evidence. Approve it to freeze the manifest, "
                "edit it and re-run gates, or choose a different commit. A frozen manifest "
                "is immutable and can be used in a run.",
                "",
            ]
        )
        return "\n".join(lines)
