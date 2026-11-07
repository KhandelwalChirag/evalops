"""Task health gates.

A task is only scored when its environment is reproducible, its gold solution
passes the verifier repeatedly, and the untouched environment fails. A task that
fails health is excluded with a reason and evidence, never silently scored.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Optional

from benchy.config import Settings
from benchy.domain import BenchmarkVersion, TaskDef
from benchy.execution.factory import GroupManager
from benchy.states import FailureClass, Verdict
from benchy.store import Store
from benchy.verification import VerificationService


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

        # 1. environment reproducibility: two fresh provisionings hash equal.
        digest_a = self._env_digest(task)
        digest_b = self._env_digest(task)
        reproducible = bool(digest_a) and digest_a == digest_b
        checks["reproducible_env"] = {
            "status": "pass" if reproducible else "fail",
            "detail": f"{digest_a[:16]}… == {digest_b[:16]}…" if reproducible else "digests differ",
        }

        # 2. gold passes repeatedly on the same artifacts.
        if task.verifier_mode == "artifact":
            gold_artifacts = {
                str(k): str(v) for k, v in (secrets.get("gold_files") or {}).items()
            }
            gold_patch = ""
        else:
            gold_patch = json.dumps(secrets.get("gold_patch") or {}, sort_keys=True)
            gold_artifacts = {}
        gold_ok = False
        gold_detail = ""
        if gold_patch or gold_artifacts:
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
            report_repeats = []
        checks["gold_passes"] = {
            "status": "pass" if gold_ok else "fail",
            "detail": gold_detail,
            "repeats": report_repeats,
        }

        # 3. untouched environment fails.
        baseline = self.verifier.run(
            run_id="run_health",
            trial_id=f"trial_health_empty_{task.task_id}",
            task=task,
            secrets=secrets,
            patch="",
            artifacts={},
            repeats=1,
        )
        untouched_fails = baseline.verdict is Verdict.FAIL
        checks["untouched_env_fails"] = {
            "status": "pass" if untouched_fails else "fail",
            "detail": (
                "baseline correctly fails"
                if untouched_fails
                else f"baseline did not fail (verdict={baseline.verdict})"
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
        group = self.groups.create(
            run_id="run_health",
            trial_id="trial_health_env",
            purpose="health",
            recipe_id=f"health-{task.fingerprint[:12]}",
            environment={
                "base_image": task.environment.get("base_image") or "python:3.12-slim",
                "workdir": task.environment.get("workdir") or "/workspace",
            },
            resources={
                "cpus": task.resources.get("cpus", 1.0),
                "memory_mb": task.resources.get("memory_mb", 512),
            },
            seed_files={str(k): str(v) for k, v in (task.environment.get("files") or {}).items()},
        )
        try:
            return group.tree_hash()
        finally:
            self.groups.destroy(group)

    def check_benchmark(
        self, bmv: BenchmarkVersion, *, repeats: int = 3
    ) -> dict[str, Any]:
        results = [self.check_task(bmv, task, repeats=repeats) for task in bmv.tasks]
        broken = [result for result in results if result.status == "broken"]
        health = "broken" if broken else "healthy"
        self.store.set_benchmark_health(bmv.benchmark_version_id, health)
        return {
            "benchmark_version_id": bmv.benchmark_version_id,
            "health": health,
            "tasks": [result.to_dict() for result in results],
            "broken": [result.task_id for result in broken],
        }
