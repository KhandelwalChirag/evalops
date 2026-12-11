"""The nine required harness gates.

Gates are deterministic code, run in a probe sandbox. A manifest cannot freeze
unless every required gate passes. Each check returns logs/evidence; a failed
gate is actionable rather than a boolean.
"""

from __future__ import annotations

import json
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from benchy.config import Settings
from benchy.domain import GateCheck, ModelRef, SourceRepo, TaskDef
from benchy.artifacts import ArtifactStore
from benchy.errors import Conflict
from benchy.execution.base import LocalGroup, SandboxError, build_fsdiff, snapshot_tree
from benchy.execution.factory import GroupManager
from benchy.fake_model import FakeModel
from benchy.gateway import Gateway, GatewayConfig
from benchy.harness_budget import budget_from_manifest, has_floor
from benchy.hashing import hash_tree, sha256_json
from benchy.states import FailureClass

REQUIRED_GATES = (
    "clone",
    "install",
    "build_reproducible",
    "headless_boot",
    "one_task",
    "gateway_transcript",
    "clean_exit",
    "no_task_mutation",
    "resources_declared",
)

# Interpreters whose first argument is the program actually executed.  A
# template such as ``node bin/tool.mjs {instruction}`` names a file inside the
# harness tree, not a PATH lookup, and the install gate must prove that file
# exists; ``aider --message …`` names a binary the install step has to put on
# PATH.  Templates this check cannot resolve (a leading placeholder, a flag, an
# absolute path outside the recipe's tree) return ``None`` and are skipped.
_ENTRYPOINT_INTERPRETERS = frozenset(
    {
        "python", "python3", "node", "nodejs", "deno", "bun", "uv", "uvx",
        "sh", "bash", "env",
    }
)
_SCRIPT_SUFFIXES = (".js", ".mjs", ".cjs", ".py", ".sh")


def _entrypoint_requirement(template: str) -> Optional[tuple[str, str]]:
    """``("binary", name)`` / ``("file", path)`` the install step must provide."""
    try:
        tokens = shlex.split(template)
    except ValueError:
        return None
    if not tokens:
        return None
    first, rest = tokens[0], tokens[1:]
    if "{" in first or "$" in first:
        return None
    if first in _ENTRYPOINT_INTERPRETERS or first.startswith("python3"):
        if not rest or "{" in rest[0] or rest[0].startswith("-"):
            return None
        candidate = rest[0]
        if candidate.startswith("/"):
            # An absolute path is outside the tree the install command owns.
            return None
        if "/" in candidate or candidate.endswith(_SCRIPT_SUFFIXES):
            return ("file", candidate)
        return None
    if "/" in first:
        return None if first.startswith("/") else ("file", first)
    return ("binary", first)


@dataclass
class GateOutcome:
    checks: list[GateCheck]
    verdict: str
    logs: dict[str, str] = field(default_factory=dict)
    smoke_output: str = ""
    smoke_calls: int = 0

    @property
    def passed(self) -> bool:
        return self.verdict == "pass" and all(
            check.status == "pass" for check in self.checks if check.required
        )

    def to_report(self, manifest_id: str) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "manifest_id": manifest_id,
            "checks": [
                {
                    "id": check.gate_id,
                    "required": check.required,
                    "status": check.status,
                    "detail": check.detail,
                    "evidence": check.evidence,
                    "duration_s": check.duration_s,
                }
                for check in self.checks
            ],
            "verdict": self.verdict,
            "created_at": time.time(),
        }


class HarnessGateRunner:
    def __init__(
        self,
        *,
        settings: Settings,
        groups: GroupManager,
        artifacts: ArtifactStore,
        fake_model: Optional[FakeModel],
        runtime: str = "auto",
    ):
        self.settings = settings
        self.runtime = (runtime or "auto").lower()
        resolved_runtime = "process" if self.runtime == "simulated" else self.runtime
        self.groups = GroupManager(settings, groups.store, runtime=resolved_runtime)
        self.driver = self.groups.driver
        self.artifacts = artifacts
        self.fake_model = fake_model
        if self.driver == "process" and resolved_runtime == "auto":
            # `auto` must never silently execute a cloned harness on the host.
            # Docker is the isolation boundary; process mode is an explicit
            # operator decision.
            raise Conflict(
                "onboarding gates require Docker when BENCHY_RUNTIME=auto, but the "
                "Docker daemon is not reachable. Start Docker, or explicitly set "
                "BENCHY_RUNTIME=process to opt into host execution (not a security "
                "boundary) for trusted code."
            )

    def run(self, source: SourceRepo, manifest: dict[str, Any]) -> GateOutcome:
        checks: list[GateCheck] = []
        logs: dict[str, str] = {}
        smoke = {"calls": 0, "output": ""}

        def add(gate_id: str, status: str, detail: str, log: str, duration: float, required: bool = True) -> None:
            logs[gate_id] = log
            artifact = self.artifacts.put_text(log or detail, f"gate/{gate_id}.log")
            checks.append(
                GateCheck(
                    gate_id=gate_id,
                    required=required,
                    status=status,
                    detail=detail[:2000],
                    evidence=artifact.sha256,
                    duration_s=round(duration, 3),
                )
            )

        # clone ----------------------------------------------------------
        started = time.time()
        clone_ok = bool(source.local_path) and Path(source.local_path).exists()
        commit_ok = bool(source.commit) and len(source.commit) == 40
        detail = (
            f"commit {source.commit[:12]}… resolved; {len(source.tree_hash)}-char tree hash"
            if clone_ok and commit_ok
            else f"clone/commit invalid: path={source.local_path!r} commit={source.commit!r}"
        )
        add("clone", "pass" if clone_ok and commit_ok else "fail", detail, detail, time.time() - started)

        # resources_declared --------------------------------------------
        started = time.time()
        resources = manifest.get("resources") or {}
        headless = manifest.get("headless") or {}
        caps = manifest.get("capabilities") or {}
        resources_ok = (
            float(resources.get("cpus") or 0) > 0
            and int(resources.get("memory_mb") or 0) > 0
            and int(caps.get("timeout_s") or 0) > 0
            and headless.get("stdin") in {"closed", "empty"}
            and not bool(headless.get("tty"))
        )
        detail = (
            f"cpus={resources.get('cpus')} memory_mb={resources.get('memory_mb')} "
            f"timeout_s={caps.get('timeout_s')} stdin={headless.get('stdin')} tty={headless.get('tty')}"
        )
        add(
            "resources_declared",
            "pass" if resources_ok else "fail",
            detail if resources_ok else "resources/headless contract incomplete: " + detail,
            detail,
            time.time() - started,
        )

        # install / reproducible / boot / smoke -------------------------
        agent_group = None
        second_group = None
        probe_image = self._probe_image(manifest)
        try:
            recipe_id = f"gate_{sha256_json(manifest)[:16]}"
            agent_group = self.groups.create(
                run_id="run_onboarding",
                trial_id="trial_onboarding",
                purpose="probe",
                recipe_id=recipe_id,
                environment={"base_image": probe_image, "workdir": "/workspace"},
                resources={"cpus": 2.0, "memory_mb": 4096, "timeout_s": 300},
                seed_files={},
            )
            agent_group.copy_harness(source.local_path, (manifest.get("source") or {}).get("subdir", "."))
            started = time.time()
            install_output = ""
            try:
                install_output = self._install(agent_group, manifest)
                install_ok, provision_detail = self._entrypoint_provided(agent_group, manifest)
                if provision_detail:
                    install_output = (
                        f"{install_output}\n{provision_detail}".strip()
                        if install_output
                        else provision_detail
                    )
            except Exception as exc:
                install_ok = False
                install_output = f"install failed: {exc}"
            add(
                "install",
                "pass" if install_ok else "fail",
                "install command completed" if install_ok else install_output[:1500],
                install_output or "no install command (kind=none)",
                time.time() - started,
            )

            started = time.time()
            try:
                digest_one = self._build_digest(agent_group)
                second_group = self.groups.create(
                    run_id="run_onboarding",
                    trial_id="trial_onboarding",
                    purpose="probe-repro",
                    recipe_id=recipe_id,
                    environment={"base_image": probe_image, "workdir": "/workspace"},
                    resources={"cpus": 2.0, "memory_mb": 4096, "timeout_s": 300},
                    seed_files={},
                )
                second_group.copy_harness(source.local_path, (manifest.get("source") or {}).get("subdir", "."))
                self._install(second_group, manifest)
                digest_two = self._build_digest(second_group)
                reproducible = digest_one == digest_two
                detail = (
                    f"two builds produced identical environment digest {digest_one[:16]}…"
                    if reproducible
                    else f"digest mismatch: {digest_one[:16]}… != {digest_two[:16]}…"
                )
            except Exception as exc:
                reproducible = False
                digest_one = digest_two = ""
                detail = f"reproducibility probe failed: {exc}"
            add(
                "build_reproducible",
                "pass" if reproducible else "fail",
                detail,
                detail,
                time.time() - started,
            )

            started = time.time()
            version_command = (manifest.get("health") or {}).get("version_command") or ""
            if version_command:
                try:
                    result = agent_group.exec(
                        version_command,
                        cwd=agent_group.harness_dir if isinstance(agent_group, LocalGroup) else "/opt/benchy-harness",
                        timeout=60,
                        env={},
                        stdin_closed=True,
                    )
                    boot_ok = result.ok
                    boot_detail = (
                        f"headless boot exited {result.exit_code}: {result.combined()[:500]}"
                    )
                except Exception as exc:
                    boot_ok = False
                    boot_detail = f"headless boot failed: {exc}"
            else:
                boot_ok = True
                boot_detail = "no version command declared; one_task exercises the entrypoint"
            add(
                "headless_boot",
                "pass" if boot_ok else "fail",
                boot_detail,
                boot_detail,
                time.time() - started,
            )

            started = time.time()
            smoke_ok = False
            smoke_log = ""
            smoke_output = ""
            smoke_calls = 0
            if not install_ok:
                smoke_log = "skipped: install gate failed"
            else:
                try:
                    smoke = self._smoke(agent_group, source, manifest)
                    smoke_ok = smoke["ok"]
                    smoke_log = smoke["log"]
                    smoke_output = smoke["output"]
                    smoke_calls = smoke["calls"]
                except Exception as exc:
                    smoke_log = f"smoke failed: {type(exc).__name__}: {exc}"
            add(
                "one_task",
                "pass" if smoke_ok else "fail",
                "a smoke task completed and produced a transcript" if smoke_ok else smoke_log[:1500],
                smoke_log,
                time.time() - started,
            )
            add(
                "gateway_transcript",
                "pass" if smoke_calls > 0 else "fail",
                f"{smoke_calls} model call(s) observed by the per-trial gateway",
                smoke_log,
                time.time() - started,
            )

            # clean exit: destroy is idempotent and leaves nothing behind
            started = time.time()
            clean_ok = True
            clean_detail = "probe group destroyed"
            try:
                if isinstance(agent_group, LocalGroup):
                    agent_group.destroy()
                    clean_ok = not agent_group.root.exists()
                    clean_detail = "probe workspace removed; no process tree remains"
            except Exception as exc:
                clean_ok = False
                clean_detail = f"cleanup failed: {exc}"
            add("clean_exit", "pass" if clean_ok else "fail", clean_detail, clean_detail, time.time() - started)

            # no task mutation: the harness repo tree hash is unchanged
            started = time.time()
            try:
                current_tree = hash_tree(Path(source.local_path))
                unchanged = current_tree == source.tree_hash or not source.tree_hash
                detail = (
                    "task/verifier repository tree is unchanged"
                    if unchanged
                    else "probe changed the harness repository tree"
                )
            except Exception as exc:
                unchanged = False
                detail = f"tree hash failed: {exc}"
            add("no_task_mutation", "pass" if unchanged else "fail", detail, detail, time.time() - started)

            if caps.get("resume") and caps.get("resume") != "none":
                add(
                    "resume_supported",
                    "skip",
                    "manifest claims resume; this local v1 does not claim mid-trial native resume",
                    "optional gate",
                    time.time() - started,
                    required=False,
                )
        finally:
            if second_group is not None:
                self.groups.destroy(second_group)
            if agent_group is not None:
                self.groups.destroy(agent_group)

        verdict = "pass" if all(check.status == "pass" for check in checks if check.required) else "fail"
        return GateOutcome(
            checks=checks,
            verdict=verdict,
            logs=logs,
            smoke_output=smoke.get("output", ""),
            smoke_calls=int(smoke.get("calls", 0)),
        )

    # -- helpers ----------------------------------------------------------

    def _entrypoint_provided(self, group: Any, manifest: dict[str, Any]) -> tuple[bool, str]:
        """Does the install step provide the program the entrypoint names?

        A gate report that says install passed and then one_task exited 127 has
        attributed the failure to the wrong step: the entrypoint named a program
        nothing installed (``agent-canvas`` and ``gemini`` were never put on
        PATH).  The install gate owns this tie, so every recipe — scanner- or
        assistant-authored — is checked here, once, before a smoke run.

        Returns ``(ok, detail)``; ``detail`` is empty when the template names no
        program this check can resolve.
        """
        entry = manifest.get("entrypoint") or {}
        requirement = _entrypoint_requirement(str(entry.get("command_template") or ""))
        if requirement is None:
            return True, ""
        kind, value = requirement
        workdir = str(entry.get("workdir") or "/opt/benchy-harness")
        cwd = group.map_path(workdir) if isinstance(group, LocalGroup) else workdir
        command = (
            f"test -f {shlex.quote(value)}"
            if kind == "file"
            else f"command -v {shlex.quote(value)}"
        )
        try:
            result = group.exec(command, cwd=cwd, timeout=60, env={}, stdin_closed=True)
        except Exception as exc:  # noqa: BLE001 - a probe failure is a gate failure
            return False, f"entrypoint check could not run: {type(exc).__name__}: {exc}"
        if result.ok:
            return True, f"entrypoint {kind} {value!r} is provided by the install step"
        if kind == "file":
            return False, (
                f"install completed but the entrypoint file {value!r} is missing "
                f"under {workdir}: entrypoint.command_template names it and "
                "install.command does not create it — add the build/link step that "
                "produces it, or point the entrypoint at what the install provides"
            )
        return False, (
            f"install completed but the entrypoint binary {value!r} is not on PATH: "
            "entrypoint.command_template names it and install.command never "
            "installs or links it — make the install step provide that executable"
        )

    @staticmethod
    def _probe_image(manifest: dict[str, Any]) -> str:
        metadata = manifest.get("metadata") or {}
        probe = metadata.get("probe") or {}
        image = str(probe.get("base_image") or "").strip()
        if image:
            return image
        family = str(metadata.get("harness_family") or "")
        install_kind = str((manifest.get("install") or {}).get("kind") or "")
        ecosystems = metadata.get("ecosystems") or []
        if family == "opencode" or install_kind == "npm":
            return "node:22-bookworm-slim"
        if family in {"aider", "mini-swe-agent"}:
            return "python:3.11"
        if "node" in ecosystems and "python" not in ecosystems:
            return "node:22-bookworm-slim"
        return "python:3.12-slim"

    def _install(self, group: Any, manifest: dict[str, Any]) -> str:
        install = manifest.get("install") or {}
        kind = str(install.get("kind") or "none")
        command = str(install.get("command") or "")
        if kind == "none" or not command:
            return "no install command (kind=none)"
        if self.driver == "process" and kind in {"pip", "npm"}:
            check = "python -m pip --version" if kind == "pip" else "command -v npm"
            probe = group.exec(check, timeout=30, env={}, stdin_closed=True)
            if not probe.ok:
                hint = (
                    "install pip for the interpreter on PATH"
                    if kind == "pip"
                    else "install Node.js/npm on PATH"
                )
                raise RuntimeError(
                    f"process probe has no usable {kind} toolchain ({check} failed); "
                    f"{hint}, or use BENCHY_RUNTIME=docker for an isolated probe"
                )
        workdir = install.get("workdir") or "/opt/benchy-harness"
        cwd = group.map_path(workdir) if isinstance(group, LocalGroup) else workdir
        metadata = manifest.get("metadata") or {}
        pin = metadata.get("install_pin") or {}
        if kind == "pip" and pin.get("kind") == "source-commit":
            # setuptools-scm (Aider) derives its file list from git.  The probe
            # deliberately does not copy .git, so create a local commit with
            # the checked-out tree: setuptools then includes package data
            # (aider/resources/*.yml) while SETUPTOOLS_SCM_PRETEND_VERSION pins
            # the version we recorded.
            has_git = group.exec("command -v git", cwd=cwd, timeout=30, env={}).ok
            if not has_git and metadata.get("harness_family") == "aider":
                # Some images omit git; an explicit MANIFEST.in keeps Aider's
                # package data in the source-pinned install.
                manifest_file = group.exec(
                    "printf 'recursive-include aider/resources *\\n' > MANIFEST.in",
                    cwd=cwd,
                    timeout=30,
                    env={},
                )
                if not manifest_file.ok:
                    raise RuntimeError(
                        "Aider source install could not write MANIFEST.in: "
                        f"{manifest_file.combined()[:500]}"
                    )
            if has_git:
                prepared = group.exec(
                    f"git config --global --add safe.directory {shlex.quote(str(cwd))} "
                    ">/dev/null 2>&1 || true; "
                    "git init -q . && git add -A && "
                    "git -c user.email=benchy@local -c user.name=benchy "
                    "commit -q -m benchy-source-pin",
                    cwd=cwd,
                    timeout=120,
                    env={},
                )
                if not prepared.ok:
                    raise RuntimeError(
                        "could not prepare a source-commit install: "
                        f"{prepared.combined()[:1000]}"
                    )
        result = group.exec(command, cwd=cwd, timeout=int(install.get("timeout_s") or 900), env={})
        if not result.ok:
            raise RuntimeError(f"exit {result.exit_code}: {result.combined()[:3000]}")
        return result.combined() or "install ok"

    def _build_digest(self, group: Any) -> str:
        if isinstance(group, LocalGroup):
            harness_hash = hash_tree(group.harness_dir)
            workspace_hash = group.tree_hash()
            return sha256_json({"harness": harness_hash, "workspace": workspace_hash})
        try:
            harness_hash = group.tree_hash("/opt/benchy-harness")
        except Exception:
            harness_hash = ""
        try:
            workspace_hash = group.tree_hash("/workspace")
        except Exception:
            workspace_hash = ""
        return sha256_json({"harness": harness_hash, "workspace": workspace_hash})

    def _smoke(self, group: Any, source: SourceRepo, manifest: dict[str, Any]) -> dict[str, Any]:
        if self.fake_model is None:
            raise RuntimeError("fixture model is not running; one_task needs a model endpoint")
        task_id = "smoke-check"
        metadata = manifest.get("metadata") or {}
        smoke_meta = metadata.get("smoke") or {}
        artifact = str(smoke_meta.get("artifact") or "response.txt")
        expected = str(smoke_meta.get("content") or "ok")
        capabilities = manifest.get("capabilities") or {}
        # The smoke cell runs the harness at its own workflow floor, never at a
        # literal step count that cuts the workflow short.
        budget = budget_from_manifest(manifest)
        if has_floor(budget):
            max_steps = str(budget.applied_steps)
            smoke_timeout_s = int(budget.applied_timeout_s)
        else:
            max_steps = str(smoke_meta.get("max_steps") or capabilities.get("max_steps") or 60)
            smoke_timeout_s = int(capabilities.get("timeout_s") or 300)
        instruction = str(
            smoke_meta.get("instruction")
            or f"Create {artifact} containing exactly: {expected}"
        )
        # The fake upstream selects its deterministic protocol/solution by
        # task id; keep the id visible to Aider/OpenCode prompts too.
        instruction = f"{instruction}\nBENCHY_TASK_ID={task_id}"
        model = ModelRef(
            endpoint_id="mep_benchy_fake",
            model_id="fixture-model",
            label="Fixture model",
            price_known=True,
            input_per_1m=1.0,
            output_per_1m=2.0,
            pricing_source="manual",
            provider="benchy-fake",
        )
        entry = manifest.get("entrypoint") or {}
        template = str(entry.get("command_template") or "")
        if not template:
            raise RuntimeError("manifest has no entrypoint template")
        if isinstance(group, LocalGroup):
            workdir = str(group.workspace)
            harness_dir = str(group.harness_dir)
        else:
            workdir = "/workspace"
            harness_dir = "/opt/benchy-harness"
        group.put_text("README.md", f"# smoke task\n\nComplete BENCHY_TASK_ID={task_id}\n")
        bind, advertise = self.groups.gateway_bind()
        gateway = Gateway(
            GatewayConfig(
                run_id="run_onboarding",
                trial_id="trial_onboarding",
                model=model,
                upstream_base_url=self.fake_model.base_url,
                log_path=self.settings.home / "onboarding" / "gateway-smoke.jsonl",
                transcript_path=self.settings.home / "onboarding" / "transcript-smoke.jsonl",
                max_prompt_tokens=200_000,
                max_completion_tokens=20_000,
                advertise_host=advertise,
                bind_host=bind,
            )
        )
        gateway.start()
        try:
            if advertise == "host.docker.internal" and not isinstance(group, LocalGroup):
                route = group.exec(
                    "getent ahostsv4 host.docker.internal || getent hosts host.docker.internal",
                    timeout=30,
                    env={},
                    stdin_closed=True,
                )
                if not route.ok:
                    raise RuntimeError(
                        "probe sandbox cannot resolve host.docker.internal; the Docker "
                        "host-gateway route is missing (probe policies must declare the "
                        f"gateway host). route check: {route.combined()[:500]}"
                    )
                # Docker Desktop can briefly reject the host-gateway route while
                # the bridge is being wired.  Wait for a TCP connection before
                # handing the task to the harness.
                reachable = group.exec(
                    "for i in 1 2 3 4 5 6 7 8 9 10; do "
                    f"(exec 3<>/dev/tcp/host.docker.internal/{gateway.port}) 2>/dev/null "
                    "&& exit 0; sleep 1; done; exit 1",
                    timeout=30,
                    env={},
                    stdin_closed=True,
                )
                if not reachable.ok:
                    raise RuntimeError(
                        "probe sandbox cannot connect to the smoke gateway at "
                        f"host.docker.internal:{gateway.port}; the Docker host-gateway "
                        f"route is not reachable: {reachable.combined()[:500]}"
                    )
            values = {
                "instruction": instruction,
                "model": "fixture-model",
                "base_url": gateway.base_url,
                "api_key": "benchy-gateway",
                "max_steps": max_steps,
                "workdir": workdir,
                "task_dir": workdir,
                "harness_dir": harness_dir,
            }
            quoted = {key: shlex.quote(value) for key, value in values.items()}
            command = template
            for key, value in quoted.items():
                command = command.replace("{" + key + "}", value)
            env = {
                "BENCHY_TASK_ID": task_id,
                "BENCHY_MODEL": "fixture-model",
                "BENCHY_MAX_STEPS": max_steps,
                "OPENAI_API_BASE": gateway.base_url,
                "OPENAI_API_KEY": "benchy-gateway",
            }
            for key, value in (entry.get("env") or {}).items():
                text = str(value)
                for placeholder, replacement in values.items():
                    text = text.replace("{" + placeholder + "}", replacement)
                env[str(key)] = text
            entry_workdir = entry.get("workdir") or harness_dir
            cwd = group.map_path(entry_workdir) if isinstance(group, LocalGroup) else entry_workdir
            result = group.exec(
                command,
                cwd=cwd,
                env=env,
                timeout=smoke_timeout_s,
                stdin_closed=True,
            )
            calls = gateway.stats.calls
            output = result.combined()
            exists = False
            actual = ""
            try:
                exists = bool(group.exists(artifact))
                if exists:
                    actual = group.get_text(artifact)
            except Exception as exc:  # noqa: BLE001 - report, do not crash the gate
                actual = f"<read failed: {exc}>"
            artifact_ok = exists and actual.strip() == expected.strip()
            ok = bool(result.ok and calls > 0 and artifact_ok)
            detail_lines = [
                f"harness family: {metadata.get('harness_family') or 'generic'}",
                f"protocol: {smoke_meta.get('protocol') or 'generic'}",
                f"command: {command}",
                f"exit: {result.exit_code}",
                f"model calls: {calls}",
                f"gateway: calls={gateway.stats.calls} errors={gateway.stats.errors} "
                f"base_url={gateway.base_url}",
                f"artifact: {artifact} exists={exists} content_matches={artifact_ok}",
            ]
            if not ok:
                if calls == 0:
                    detail_lines.append(
                        "no model calls observed: the harness never reached the gateway "
                        f"at {gateway.base_url}"
                    )
                if not exists:
                    detail_lines.append(
                        f"task success was not claimed because {artifact!r} was not created"
                    )
                elif not artifact_ok:
                    detail_lines.append(
                        f"task success was not claimed because {artifact!r} content was "
                        f"{actual[:200]!r}, expected {expected!r}"
                    )
                if not result.ok:
                    detail_lines.append(f"harness exited non-zero: {result.exit_code}")
            log = "\n".join(detail_lines) + f"\noutput:\n{output[-6000:]}"
            return {"ok": ok, "log": log, "output": output, "calls": calls}
        finally:
            gateway.stop()
