"""Task health gates.

A task is only scored when its environment is reproducible, its gold solution
passes the verifier repeatedly, and the untouched environment fails. A task that
fails health is excluded with a reason and evidence, never silently scored.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from benchy.config import Settings
from benchy.domain import BenchmarkVersion, TaskDef
from benchy.execution.base import LocalGroup
from benchy.execution.factory import GroupManager
from benchy.hashing import sha256_json
from benchy.states import FailureClass, Verdict
from benchy.store import Store
from benchy.verification import (
    EMPTY_TREE_HASH,
    VerificationService,
    build_spec,
    collect_task_artifacts,
    ensure_agent_image,
    environment_spec_digest,
    write_group_file,
)


@dataclass
class TaskHealth:
    task_id: str
    status: str  # healthy | broken
    detail: str
    checks: dict[str, dict[str, Any]] = field(default_factory=dict)
    report: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "status": self.status,
            "detail": self.detail,
            "checks": self.checks,
            "report": self.report,
        }


class HealthService:
    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        groups: GroupManager,
        verifier: Optional[VerificationService] = None,
    ):
        self.settings = settings
        self.store = store
        self.groups = groups
        self.verifier = verifier or VerificationService(settings, store, groups)

    def check_task(
        self,
        bmv: BenchmarkVersion,
        task: TaskDef,
        *,
        repeats: int = 3,
    ) -> TaskHealth:
        secrets = self.store.task_secrets(bmv.benchmark_version_id, task.task_id)
        checks: dict[str, dict[str, Any]] = {}
        if task.metadata.get("shared_verifier") or bmv.provenance.get("shared_verifier"):
            return TaskHealth(
                task_id=task.task_id,
                status="broken",
                detail="task shares a verifier with another task; rejected by policy",
                checks={"shared_verifier": {"status": "fail"}},
            )

        # 1. environment reproducibility: validate the actual recipe/image and
        # hash two fresh provisionings. An empty workspace hash is explicitly
        # rejected: it proves nothing about the image or task tree.
        try:
            digest_a = self._env_digest(task)
            digest_b = self._env_digest(task)
            reproducible = (
                bool(digest_a)
                and digest_a != EMPTY_TREE_HASH
                and digest_a == digest_b
            )
            detail = (
                f"{digest_a[:16]}… == {digest_b[:16]}… (image + workspace tree)"
                if reproducible
                else f"digests differ: {digest_a[:16]}… vs {digest_b[:16]}…"
            )
        except Exception as exc:  # noqa: BLE001 - a broken environment is a failed gate
            reproducible = False
            detail = f"environment validation failed: {type(exc).__name__}: {exc}"
        checks["reproducible_env"] = {
            "status": "pass" if reproducible else "fail",
            "detail": detail[:1000],
        }

        # 2. gold passes repeatedly on the same artifacts. Separate-verifier
        # tasks run their gold command in a fresh agent sandbox built from
        # environment/Dockerfile; the verifier then receives only artifacts.
        agent_spec = build_spec(task, "agent")
        has_agent_build = bool(
            agent_spec.get("dockerfile") and agent_spec.get("build_context")
        )
        gold_files = {
            str(k): str(v) for k, v in (secrets.get("gold_files") or {}).items()
        }
        gold_command = str(secrets.get("gold_command") or "")
        if task.verifier_mode == "artifact":
            if has_agent_build or gold_command:
                gold_artifacts, gold_agent_error = self._artifact_artifacts(
                    task, secrets, run_gold=True
                )
            else:
                gold_artifacts = gold_files
                gold_agent_error = ""
            gold_patch = ""
        else:
            gold_patch = json.dumps(secrets.get("gold_patch") or {}, sort_keys=True)
            gold_artifacts = {}
            gold_agent_error = ""
        gold_ok = False
        gold_detail = ""
        report_repeats: list[dict[str, Any]] = []
        if gold_agent_error:
            gold_detail = gold_agent_error
        elif gold_patch or gold_artifacts:
            outcome = self.verifier.run(
                run_id="run_health",
                trial_id=f"trial_health_{task.task_id}",
                task=task,
                secrets=secrets,
                patch=gold_patch,
                artifacts=gold_artifacts,
                repeats=repeats,
            )
            gold_ok = outcome.verdict is Verdict.PASS and not outcome.excluded
            gold_detail = (
                f"{outcome.confidence}: {', '.join(r.verdict.value for r in outcome.repeats)}"
                if outcome.repeats
                else outcome.detail
            )
            report_repeats = [r.to_dict() for r in outcome.repeats]
        else:
            gold_detail = "no gold material recorded; cannot establish a passing baseline"
        checks["gold_passes"] = {
            "status": "pass" if gold_ok else "fail",
            "detail": gold_detail,
            "repeats": report_repeats,
        }

        # 3. untouched environment fails.
        if task.verifier_mode == "artifact" and (has_agent_build or gold_command):
            baseline_artifacts, baseline_error = self._artifact_artifacts(
                task, secrets, run_gold=False
            )
        else:
            baseline_artifacts, baseline_error = {}, ""
        baseline = self.verifier.run(
            run_id="run_health",
            trial_id=f"trial_health_empty_{task.task_id}",
            task=task,
            secrets=secrets,
            patch="",
            artifacts=baseline_artifacts,
            repeats=1,
        )
        untouched_fails = baseline.verdict is Verdict.FAIL
        checks["untouched_env_fails"] = {
            "status": "pass" if untouched_fails else "fail",
            "detail": (
                "baseline correctly fails"
                if untouched_fails
                else (
                    f"baseline did not fail (verdict={baseline.verdict})"
                    + (f"; artifact collection: {baseline_error}" if baseline_error else "")
                )
            ),
        }
        healthy = reproducible and gold_ok and untouched_fails
        failed = [name for name, check in checks.items() if check["status"] != "pass"]
        detail = (
            "all health gates passed"
            if healthy
            else "failed: " + ", ".join(failed)
        )
        report = {
            "benchmark_version_id": bmv.benchmark_version_id,
            "task_id": task.task_id,
            "fingerprint": task.fingerprint,
            "checks": checks,
            "gold_repeats": repeats,
        }
        self.store.save_task_health(
            bmv.benchmark_version_id, task.task_id, "healthy" if healthy else "broken", detail, report
        )
        return TaskHealth(
            task_id=task.task_id,
            status="healthy" if healthy else "broken",
            detail=detail,
            checks=checks,
            report=report,
        )

    def _env_digest(self, task: TaskDef) -> str:
        # Validate/build the declared environment first. Hash the build context
        # and Dockerfile even when the runtime can only expose a workspace.
        spec_digest = environment_spec_digest(task, include_images=True)
        agent_spec = build_spec(task, "agent")
        has_agent_build = bool(
            agent_spec.get("dockerfile") and agent_spec.get("build_context")
        )
        base_image = ensure_agent_image(task)
        group = self.groups.create(
            run_id="run_health",
            trial_id="trial_health_env",
            purpose="health",
            recipe_id=f"health-{task.fingerprint[:12]}",
            environment={
                "base_image": base_image,
                "workdir": task.environment.get("workdir") or "/workspace",
            },
            resources={
                "cpus": task.resources.get("cpus", 1.0),
                "memory_mb": task.resources.get("memory_mb", 512),
                "timeout_s": task.resources.get("timeout_s", 900),
            },
            seed_files={str(k): str(v) for k, v in (task.environment.get("files") or {}).items()},
        )
        try:
            workspace_hash = group.tree_hash()
        finally:
            self.groups.destroy(group)
        if not workspace_hash or workspace_hash == EMPTY_TREE_HASH:
            # A plain base image with an empty workspace is not evidence of a
            # reproducible task environment (the original false pass).
            if not has_agent_build:
                raise ValueError(
                    "empty workspace hash: the task provides no files and no "
                    "environment image/build context"
                )
            workspace_hash = "image:" + base_image
        return sha256_json({"environment": spec_digest, "workspace": workspace_hash})

    def _artifact_artifacts(
        self,
        task: TaskDef,
        secrets: dict[str, Any],
        *,
        run_gold: bool,
    ) -> tuple[dict[str, str], str]:
        """Run (or skip) gold in a fresh agent sandbox and collect artifacts."""
        agent_spec = build_spec(task, "agent")
        has_agent_build = bool(
            agent_spec.get("dockerfile") and agent_spec.get("build_context")
        )
        gold_files = {
            str(k): str(v) for k, v in (secrets.get("gold_files") or {}).items()
        }
        gold_command = str(secrets.get("gold_command") or "")
        if not has_agent_build and not gold_command:
            # Simple artifact fixtures declare gold artifacts directly; there
            # is no agent image or gold command to execute.
            return (gold_files if run_gold else {}), ""

        workdir = str(task.environment.get("workdir") or "/workspace")
        try:
            base_image = ensure_agent_image(task)
        except Exception as exc:  # noqa: BLE001
            return {}, f"agent image unavailable: {type(exc).__name__}: {exc}"
        resources = dict(task.resources)
        resources.setdefault("timeout_s", 900)
        group = None
        staging = self.settings.run_dir("run_health") / "staging" / (
            f"{task.task_id}-{'gold' if run_gold else 'baseline'}"
        )
        try:
            group = self.groups.create(
                run_id="run_health",
                trial_id=f"trial_health_{task.task_id}_{'gold' if run_gold else 'baseline'}",
                purpose="health",
                recipe_id=f"health-agent-{task.task_id}-{'gold' if run_gold else 'baseline'}",
                environment={
                    "base_image": base_image,
                    "workdir": workdir,
                    "files": dict(task.environment.get("files") or {}),
                    "network": False,
                },
                resources=resources,
                seed_files={
                    str(k): str(v)
                    for k, v in (task.environment.get("files") or {}).items()
                },
                task_metadata=dict(task.metadata or {}),
            )
            if run_gold:
                # Gold lives outside the artifact tree (/solution/...) so a
                # structural verifier cannot mistake gold for submitted work.
                for path, content in gold_files.items():
                    write_group_file(group, path, content)
                if gold_command:
                    cwd: Any = group.map_path(workdir) if isinstance(group, LocalGroup) else workdir
                    result = group.exec(
                        gold_command,
                        cwd=cwd,
                        timeout=int(resources.get("timeout_s") or 900),
                        env={},
                        stdin_closed=True,
                    )
                    if not result.ok:
                        return {}, (
                            f"gold command failed ({result.exit_code}): "
                            f"{result.combined()[:800]}"
                        )
            artifacts, missing = collect_task_artifacts(group, task, staging)
            if missing:
                return artifacts, "missing declared artifact(s): " + ", ".join(missing[:5])
            return artifacts, ""
        except Exception as exc:  # noqa: BLE001 - surface as a failed gate
            return {}, f"{type(exc).__name__}: {exc}"
        finally:
            if group is not None:
                self.groups.destroy(group)

    def check_benchmark(
        self,
        bmv: BenchmarkVersion,
        *,
        repeats: int = 3,
        on_task: Optional[
            Callable[[int, int, TaskDef, Optional[TaskHealth]], None]
        ] = None,
    ) -> dict[str, Any]:
        """Check every task, reporting honest per-task progress.

        ``on_task(index, total, task, result)`` is called with ``result=None``
        immediately before a task starts and with the real result afterwards.
        A task is never reported healthy until its gates have actually passed.
        If a check raises unexpectedly the exception propagates; the job fails
        with its detail and the task's previous health is left untouched rather
        than being relabelled.
        """
        total = len(bmv.tasks)
        results: list[TaskHealth] = []
        for index, task in enumerate(bmv.tasks, start=1):
            if on_task is not None:
                on_task(index, total, task, None)
            result = self.check_task(bmv, task, repeats=repeats)
            results.append(result)
            if on_task is not None:
                on_task(index, total, task, result)
        broken = [result for result in results if result.status == "broken"]
        health = "broken" if broken else "healthy"
        self.store.set_benchmark_health(bmv.benchmark_version_id, health)
        return {
            "benchmark_version_id": bmv.benchmark_version_id,
            "health": health,
            "tasks": [result.to_dict() for result in results],
            "broken": [result.task_id for result in broken],
        }
