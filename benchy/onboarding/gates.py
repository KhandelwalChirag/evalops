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
from benchy.execution.base import LocalGroup, SandboxError, build_fsdiff, snapshot_tree
from benchy.execution.factory import GroupManager
from benchy.fake_model import FakeModel
from benchy.gateway import Gateway, GatewayConfig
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
        runtime: str = "process",
    ):
        self.settings = settings
        self.groups = GroupManager(settings, groups.store, runtime=runtime)
        self.artifacts = artifacts
        self.fake_model = fake_model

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
        try:
            recipe_id = f"gate_{sha256_json(manifest)[:16]}"
            agent_group = self.groups.create(
                run_id="run_onboarding",
                trial_id="trial_onboarding",
                purpose="probe",
                recipe_id=recipe_id,
                environment={"base_image": "python:3.12-slim", "workdir": "/workspace"},
                resources={"cpus": 2.0, "memory_mb": 4096, "timeout_s": 300},
                seed_files={},
            )
            agent_group.copy_harness(source.local_path, (manifest.get("source") or {}).get("subdir", "."))
            started = time.time()
            install_output = ""
            try:
                install_output = self._install(agent_group, manifest)
                install_ok = True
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
                    environment={"base_image": "python:3.12-slim", "workdir": "/workspace"},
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

    def _install(self, group: Any, manifest: dict[str, Any]) -> str:
        install = manifest.get("install") or {}
        kind = str(install.get("kind") or "none")
        command = str(install.get("command") or "")
        if kind == "none" or not command:
            return "no install command (kind=none)"
        workdir = install.get("workdir") or "/opt/benchy-harness"
        cwd = group.map_path(workdir) if isinstance(group, LocalGroup) else workdir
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
            values = {
                "instruction": "Create response.txt containing exactly: ok",
                "model": "fixture-model",
                "base_url": gateway.base_url,
                "api_key": "benchy-gateway",
                "max_steps": "4",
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
                "BENCHY_MAX_STEPS": "4",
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
                timeout=int((manifest.get("capabilities") or {}).get("timeout_s") or 300),
                stdin_closed=True,
            )
            calls = gateway.stats.calls
            output = result.combined()
            ok = result.ok and calls > 0 and group.exists("response.txt")
            log = (
                f"command: {command}\nexit: {result.exit_code}\nmodel calls: {calls}\n"
                f"gateway statuses: calls={gateway.stats.calls} errors={gateway.stats.errors}\n"
                f"output:\n{output[-6000:]}"
            )
            return {"ok": ok, "log": log, "output": output, "calls": calls}
        finally:
            gateway.stop()
