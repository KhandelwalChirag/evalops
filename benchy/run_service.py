"""Run lifecycle: create → plan → start → pause/resume/cancel/retry → finalize.

The run spec is immutable from creation. Planning resolves exactly what will be
measured before a container exists; starting freezes the trial matrix; the
worker owns execution; finalization writes the report and portable evidence.
"""

from __future__ import annotations

import socket
import threading
import time
from dataclasses import replace
from typing import Any, Mapping, Optional

from benchy import build_info
from benchy.artifacts import ArtifactStore, trial_artifact_name
from benchy.config import Settings
from benchy.filelock import exclusive_file_lock
from benchy.domain import (
    Action,
    Arm,
    BenchmarkVersion,
    Budget,
    Concurrency,
    Retries,
    Run,
    RunPlan,
    RunSpec,
    Trial,
    VerificationPolicy,
)
from benchy.errors import Conflict, HealthBlocked, NotFound, PreflightFailed, ValidationError
from benchy.execution.factory import GroupManager
from benchy.hashing import now, sha256_json
from benchy.ids import deterministic_id, new_id
from benchy.observability import (
    SPAN_RUN_PLAN,
    benchy_attributes,
    get_metrics,
    get_tracer,
)
from benchy.planner import Planner, local_capacity
from benchy.model_preflight import FULL_RUN_TASK_COUNT, ModelPreflight, PreflightResult
from benchy.report import (
    EvidenceService,
    build_summary,
    render_html,
    render_markdown,
)
from benchy.states import (
    ActionStatus,
    ActionType,
    FailureClass,
    ManifestStatus,
    RunStatus,
    TrialState,
    ensure_run,
)
from benchy.store import Store


class RunService:
    def __init__(
        self,
        settings: Settings,
        store: Store,
        artifacts: ArtifactStore,
        groups: GroupManager,
        evidence: Optional[EvidenceService] = None,
        preflight: Optional[ModelPreflight] = None,
    ):
        self.settings = settings
        self.store = store
        self.artifacts = artifacts
        self.groups = groups
        self.evidence = evidence or EvidenceService(settings, store, artifacts)
        self.preflight = preflight or ModelPreflight(settings, store)
        self._finalize_locks: dict[str, threading.RLock] = {}
        self._lock_guard = threading.Lock()

    def _lock(self, run_id: str) -> threading.RLock:
        with self._lock_guard:
            return self._finalize_locks.setdefault(run_id, threading.RLock())

    # -- creation ---------------------------------------------------------

    def create(
        self,
        *,
        project_id: str,
        harness_manifest_id: str,
        arms: list[dict[str, Any]],
        benchmark_version_id: str,
        task_ids: list[str],
        trials_per_task: int = 1,
        budget: dict[str, Any] | None = None,
        concurrency: dict[str, Any] | None = None,
        retries: dict[str, Any] | None = None,
        verification: dict[str, Any] | None = None,
        baseline_run_id: str | None = None,
        idempotency_key: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> Run:
        project = self.store.get_project(project_id)
        harness = self.store.get_harness(harness_manifest_id)
        if harness.status is not ManifestStatus.FROZEN:
            raise ValidationError(
                "harness_manifest_id must reference a frozen manifest",
                fields={"harness_manifest_id": harness.status.value},
            )
        bmv = self.store.get_benchmark_version(benchmark_version_id)
        benchmark = self.store.get_benchmark(bmv.benchmark_id)
        if benchmark.project_id != project_id and benchmark.project_id != "benchy:builtin":
            # Built-ins are shared read-only fixtures; user benchmarks are
            # project-scoped.
            if benchmark.source.startswith("benchy://"):
                pass
            else:
                raise ValidationError("benchmark does not belong to this project")

        resolved_arms: list[dict[str, Any]] = []
        if arms:
            for raw in arms:
                arm_bmv = str(raw.get("benchmark_version_id") or benchmark_version_id)
                arm_version = self.store.get_benchmark_version(arm_bmv)
                arm_benchmark = self.store.get_benchmark(arm_version.benchmark_id)
                if arm_benchmark.project_id != project_id and not arm_benchmark.source.startswith(
                    "benchy://"
                ):
                    raise ValidationError("benchmark does not belong to this project")
                model_ids = raw.get("model_ids") or ([raw["model_id"]] if raw.get("model_id") else [])
                if not model_ids:
                    raise ValidationError("arm must name at least one model")
                for model_ref in model_ids:
                    model = self.store.resolve_model(str(model_ref), project_id)
                    resolved_arms.append({"benchmark_version_id": arm_bmv, "model": model})
        else:
            raise ValidationError("arms must not be empty")

        draft = RunSpec(
            project_id=project_id,
            harness_manifest_id=harness_manifest_id,
            arms=[Arm(benchmark_version_id=a["benchmark_version_id"], model=a["model"]) for a in resolved_arms],
            task_ids=task_ids,
            trials_per_task=int(trials_per_task),
            budget=Budget.from_dict(budget or {}),
            concurrency=Concurrency.from_dict(concurrency or {}),
            retries=Retries.from_dict(retries or {}),
            verification=VerificationPolicy.from_dict(verification or {}),
            baseline_run_id=baseline_run_id,
            metadata=dict(metadata or {}),
            idempotency_key=idempotency_key,
        )
        if idempotency_key:
            run_id = deterministic_id("run", project_id, "idempotent", idempotency_key)
        else:
            run_id = deterministic_id("run", project_id, draft.digest(), new_id("evt"))
        sealed = RunSpec(
            project_id=draft.project_id,
            harness_manifest_id=draft.harness_manifest_id,
            arms=draft.arms,
            task_ids=draft.task_ids,
            trials_per_task=draft.trials_per_task,
            budget=draft.budget,
            concurrency=draft.concurrency,
            retries=draft.retries,
            verification=draft.verification,
            run_id=run_id,
            baseline_run_id=draft.baseline_run_id,
            metadata=draft.metadata,
            idempotency_key=idempotency_key,
        ).seal()
        try:
            existing = self.store.get_run(run_id)
            if existing.spec.spec_hash == sealed.spec_hash:
                return existing
            raise Conflict("run id collision with a different measurement")
        except NotFound:
            pass
        run = Run(
            run_id=run_id,
            project_id=project_id,
            status=RunStatus.DRAFT,
            spec=sealed,
            # The build that submitted this run, kept outside the sealed spec so
            # the spec hash (and idempotency) is unchanged. The report compares
            # it with the build that finalised the run: a bundle must be able to
            # say whether one process's code produced its own number (t_84f3c7ef).
            recovery={
                "preflight_exclusions": [],
                "build": {"submitted": build_info.executing_identity()},
            },
        )
        self.store.create_run(run, [])
        self.store.append_event(
            run_id,
            "run.created",
            {
                "project_id": project_id,
                "harness_manifest_id": harness_manifest_id,
                "benchmark_version_id": benchmark_version_id,
                "tasks": len(task_ids),
                "arms": len(resolved_arms),
                "spec_hash": sealed.spec_hash,
            },
        )
        return self.store.get_run(run_id)

    # -- planning / start -------------------------------------------------

    def _health_blocked(
        self,
        run: Run,
        bmvs: dict[str, BenchmarkVersion],
        health_by_bmv: dict[str, dict[str, str]],
    ) -> HealthBlocked | None:
        """Return a HEALTH_BLOCKED error when every selected task is broken.

        Capacity exclusions are owned by the planner; this check only fires
        when no task could run because its health gate failed. Unknown task
        ids are left to the planner so its validation message is preserved.
        """
        rows: list[tuple[BenchmarkVersion, Any, str, dict[str, Any]]] = []
        found_ids: set[str] = set()
        for bmv_id in sorted(bmvs):
            bmv = bmvs[bmv_id]
            by_id = {task.task_id: task for task in bmv.tasks}
            for task_id in run.spec.task_ids:
                if task_id not in by_id:
                    continue
                found_ids.add(task_id)
                health_row = self.store.task_health(bmv_id).get(task_id, {})
                status = health_by_bmv.get(bmv_id, {}).get(task_id, bmv.health)
                rows.append((bmv, by_id[task_id], status, health_row))
        if set(run.spec.task_ids) - found_ids:
            # Unknown task ids keep the planner's validation message.
            return None
        if not rows or any(status != "broken" for _, _, status, _ in rows):
            return None
        details: list[str] = []
        fields: dict[str, str] = {}
        health_commands: list[str] = []
        for bmv, task, _status, health_row in rows:
            detail = str(health_row.get("detail") or "health gate failed for this task")
            checks = (health_row.get("report") or {}).get("checks") or {}
            failed = [
                str(name)
                for name, check in checks.items()
                if isinstance(check, dict) and check.get("status") != "pass"
            ]
            suffix = f"; failed checks: {', '.join(failed)}" if failed else ""
            details.append(f"{task.task_id} ({bmv.benchmark_version_id}): {detail}{suffix}")
            fields[task.task_id] = f"broken: {detail}{suffix}"
            command = (
                f"benchy benchmarks health --benchmark-id {bmv.benchmark_id} "
                f"--version {bmv.version}"
            )
            if command not in health_commands:
                health_commands.append(command)
        fields["health"] = "; ".join(health_commands)
        return HealthBlocked(
            "no healthy tasks; every selected task was excluded by its health gate: "
            + "; ".join(details)
            + ". Re-run the health gates with: "
            + " ; ".join(health_commands),
            fields=fields,
        )

    def plan(self, run_id: str) -> RunPlan:
        run = self.store.get_run(run_id)
        if run.status not in {RunStatus.DRAFT, RunStatus.PLANNED}:
            if run.plan is not None:
                return run.plan
            raise Conflict(f"run is {run.status.value}; it cannot be planned")
        manifest = self.store.get_harness(run.spec.harness_manifest_id)
        if manifest.status is not ManifestStatus.FROZEN:
            raise ValidationError("the harness manifest is not frozen")
        bmv_ids = {arm.benchmark_version_id for arm in run.spec.arms}
        bmvs = {bmv_id: self.store.get_benchmark_version(bmv_id) for bmv_id in bmv_ids}
        health_by_bmv = {
            bmv_id: {
                task_id: row["status"]
                for task_id, row in self.store.task_health(bmv_id).items()
            }
            for bmv_id in bmv_ids
        }
        health_blocked = self._health_blocked(run, bmvs, health_by_bmv)
        if health_blocked is not None:
            raise health_blocked
        tracer = get_tracer()
        span_attrs = benchy_attributes(
            run_id=run_id,
            task_id=",".join(sorted(run.spec.task_ids)),
            node_id="local",
        )
        with tracer.span(SPAN_RUN_PLAN, span_attrs) as span:
            planned = Planner(self.settings, self.store).plan(
                run.spec,
                benchmark_versions=bmvs,
                manifest_hash=manifest.content_hash,
                runtime=self.groups.driver,
                health_by_bmv=health_by_bmv,
            )
            span.set_attribute("benchy.plan.trials", planned.plan.trials)
            span.set_attribute("benchy.plan.arms", planned.plan.arms)
            span.set_attribute("benchy.plan.excluded_tasks", len(planned.excluded))
            span.set_attribute("benchy.plan.estimated_cost_usd", planned.plan.estimated_cost_usd)
        self.store.set_run_plan(run_id, planned.plan)
        recovery = dict(run.recovery or {})
        recovery["preflight_exclusions"] = planned.excluded
        recovery["planned_at"] = now()
        recovery["runtime"] = self.groups.driver
        recovery["isolated"] = self.groups.isolated
        self.store.set_run_recovery(run_id, recovery)
        if run.status is RunStatus.DRAFT:
            ensure_run(RunStatus.DRAFT, RunStatus.PLANNED)
            self.store.set_run_status(run_id, RunStatus.PLANNED)
        self.store.append_event(
            run_id,
            "run.planned",
            {
                "trials": planned.plan.trials,
                "arms": planned.plan.arms,
                "estimated_cost_usd": planned.plan.estimated_cost_usd,
                "cost_status": planned.plan.cost_status,
                "estimated_wall_clock_s": planned.plan.estimated_wall_clock_s,
                "warnings": planned.plan.warnings,
                "budget_ok": planned.plan.budget_ok,
                "excluded_tasks": [item["task_id"] for item in planned.excluded],
                "plan_hash": planned.plan.plan_hash,
            },
        )
        return planned.plan

    def _preflight_run(self, run: Run) -> list[PreflightResult]:
        """Probe every distinct model before the trial matrix is frozen.

        A full run (``FULL_RUN_TASK_COUNT`` or more selected tasks) is refused
        when a model cannot answer. A subset run proceeds and records the
        warning: a broken model is useful diagnostic evidence on a small run,
        but would waste a full measurement.
        """
        task_count = len(set(run.spec.task_ids))
        scope = str((run.spec.metadata or {}).get("scope") or "").lower()
        full_run = task_count >= FULL_RUN_TASK_COUNT and scope != "subset"
        results: list[PreflightResult] = []
        seen: set[tuple[str, str]] = set()
        for arm in run.spec.arms:
            key = (arm.model.endpoint_id, arm.model.model_id)
            if key in seen:
                continue
            seen.add(key)
            try:
                result = self.preflight.probe(
                    arm.model, task_count=task_count, full_run=full_run
                )
            except Exception as exc:  # noqa: BLE001 - a probe bug must not be a pass
                # Resolution/config errors are honest failures: do not start on
                # a model we could not even probe.
                result = PreflightResult(
                    model=arm.model.to_dict(),
                    verdict="fail",
                    reason=f"preflight could not run: {type(exc).__name__}: {exc}",
                    failure_class="config_error",
                    task_count=task_count,
                    full_run=full_run,
                )
            results.append(result)

        failures = [result for result in results if result.verdict == "fail"]
        warnings = [
            f"{result.model.get('ref') or result.model.get('model_id')}: {result.reason}"
            for result in results
            if result.verdict == "warn"
        ]
        # Merge into the freshest recovery document. `start()` wrote the disk
        # preflight into it after this call's `run` object was loaded; using the
        # stale object would silently drop that record.
        current = self.store.get_run(run.run_id)
        recovery = dict(current.recovery or {})
        recovery["preflight"] = [result.to_dict() for result in results]
        recovery["preflight_warnings"] = warnings
        recovery["preflight_required"] = full_run
        self.store.set_run_recovery(run.run_id, recovery)
        self.store.append_event(
            run.run_id,
            "run.preflight",
            {
                "task_count": task_count,
                "full_run": full_run,
                "verdicts": [
                    {
                        "model_ref": result.model.get("ref", ""),
                        "verdict": result.verdict,
                        "failure_class": result.failure_class,
                        "reason": result.reason,
                    }
                    for result in results
                ],
                "warnings": warnings,
            },
        )
        if failures and full_run:
            first = failures[0]
            detail = (
                f"model preflight failed for {first.model.get('ref') or first.model.get('model_id')}: "
                f"{first.reason}. A full run ({task_count} tasks, at least "
                f"{FULL_RUN_TASK_COUNT}) is not started on a model that cannot answer. "
                "Fix the entitlement/key/model id, or run a smaller subset to diagnose."
            )
            raise PreflightFailed(
                detail,
                fields={
                    "model_ref": str(first.model.get("ref") or ""),
                    "verdict": first.verdict,
                    "failure_class": first.failure_class or "unknown",
                    "reason": first.reason,
                    "task_count": str(task_count),
                    "remediation": (
                        "check provider/model/base_url/key, or use a subset run "
                        f"(fewer than {FULL_RUN_TASK_COUNT} tasks)"
                    ),
                },
            )
        return results

    def _live_workers(self) -> list[dict[str, Any]]:
        return self.store.live_workers(
            ttl_s=max(15.0, float(self.settings.heartbeat_s) * 3),
            host=socket.gethostname() or "localhost",
        )

    def foreign_worker(self) -> dict[str, Any] | None:
        """The live worker that would execute this process's runs with other code.

        ``None`` when no worker owns the home or when the owner is this build.
        An unprovable build is a refusal: "some process, unknown code" is not a
        measurement.
        """
        mine = build_info.executing_identity()
        for worker in self._live_workers():
            if build_info.same_build(worker.get("build"), mine) is not True:
                return worker
        return None

    def ensure_single_build(self) -> None:
        """Refuse to enqueue measurement work for a different build's worker.

        ``handoff evaluate --wait`` used to create runs and wait on *any* worker
        in the database; a stale ``benchy up`` from the shared checkout then
        executed them with old code and the bundle could not say so
        (t_84f3c7ef). One home, one build at a time is what this enforces.
        """
        other = self.foreign_worker()
        if other is None:
            return
        mine = build_info.executing_identity()
        raise Conflict(
            "this home is owned by a different benchy build: the live worker is "
            f"{build_info.describe(other.get('build'))} (pid {other.get('pid')}), "
            f"this process is {build_info.describe(mine)}. Runs it executed would "
            "be a mixed-code measurement, so nothing was enqueued. Stop that "
            "worker (ops/bin/benchy-service stop) or run from its checkout."
        )

    def start(self, run_id: str, *, reason: str = "user requested start") -> Run:
        run = self.store.get_run(run_id)
        if run.status is RunStatus.QUEUED or run.status is RunStatus.RUNNING:
            return run
        if run.status not in {RunStatus.DRAFT, RunStatus.PLANNED}:
            raise Conflict(f"run is {run.status.value}; it cannot start")
        self.ensure_single_build()
        plan = run.plan or self.plan(run_id)
        run = self.store.get_run(run_id)
        if not plan.budget_ok:
            raise ValidationError(
                "the plan is over budget; adjust the budget or task matrix",
                fields={"plan": "; ".join(plan.warnings)},
            )
        manifest = self.store.get_harness(run.spec.harness_manifest_id)
        if manifest.status is not ManifestStatus.FROZEN:
            raise ValidationError("the harness manifest is not frozen")
        # Disk safety is part of preflight: warn loudly, refuse below the error
        # threshold. The check is on BENCHY_HOME because runs, artifacts, and
        # bundles all live there.
        from benchy.retention import disk_preflight

        disk = disk_preflight(self.settings)
        recovery = dict(run.recovery or {})
        recovery["disk"] = disk.to_dict()
        self.store.set_run_recovery(run_id, recovery)
        if disk.level == "error":
            self.store.append_event(run_id, "run.disk_blocked", disk.to_dict())
            raise ValidationError(
                f"not enough free disk to start a run: {disk.message}",
                fields={"disk": disk.message},
            )
        if disk.level == "warn":
            self.store.append_event(run_id, "run.disk_warning", disk.to_dict())
        self._preflight_run(run)
        runnable = {
            (item["benchmark_version_id"], item["task_id"])
            for item in plan.resolved_tasks
            if item.get("health") not in {"broken", "excluded"}
        }
        trials: list[Trial] = []
        seen: set[tuple[str, str, str, int]] = set()
        for arm in run.spec.arms:
            bmv = self.store.get_benchmark_version(arm.benchmark_version_id)
            for task in bmv.tasks:
                if (bmv.benchmark_version_id, task.task_id) not in runnable:
                    continue
                for index in range(1, run.spec.trials_per_task + 1):
                    key = (bmv.benchmark_version_id, task.task_id, arm.model.model_id, index)
                    if key in seen:
                        continue
                    seen.add(key)
                    trial_id = deterministic_id(
                        "trial",
                        run_id,
                        task.task_id,
                        arm.model.model_id,
                        arm.benchmark_version_id,
                        index,
                    )
                    trials.append(
                        Trial(
                            trial_id=trial_id,
                            run_id=run_id,
                            task_id=task.task_id,
                            model_id=arm.model.model_id,
                            trial_index=index,
                            benchmark_version_id=arm.benchmark_version_id,
                        )
                    )
        if not trials:
            raise ValidationError("no runnable trials after preflight exclusions")
        self.store.add_trials(run_id, trials)
        try:
            get_metrics().queue_depth(len(trials), run_id=run_id)
        except Exception:
            pass
        for trial in trials:
            self.store.append_event(
                run_id,
                "trial.created",
                {
                    "task_id": trial.task_id,
                    "model_id": trial.model_id,
                    "trial_index": trial.trial_index,
                    "benchmark_version_id": trial.benchmark_version_id,
                },
                trial_id=trial.trial_id,
            )
        ensure_run(run.status, RunStatus.QUEUED)
        self.store.set_run_status(run_id, RunStatus.QUEUED)
        self.store.append_event(
            run_id,
            "run.queued",
            {"reason": reason, "trials": len(trials), "plan_hash": plan.plan_hash},
            actor={"type": "human", "id": "local"},
        )
        return self.store.get_run(run_id)

    # -- actions ----------------------------------------------------------

    def pause(self, run_id: str, *, reason: str) -> Run:
        run = self.store.get_run(run_id)
        if run.status is RunStatus.PAUSED:
            return run
        ensure_run(run.status, RunStatus.PAUSED)
        self.store.set_run_status(run_id, RunStatus.PAUSED)
        self.store.append_event(
            run_id, "run.paused", {"reason": reason}, actor={"type": "human", "id": "local"}
        )
        return self.store.get_run(run_id)

    def resume(self, run_id: str, *, reason: str) -> Run:
        run = self.store.get_run(run_id)
        if run.status in {RunStatus.QUEUED, RunStatus.RUNNING}:
            return run
        if run.status is not RunStatus.PAUSED:
            raise Conflict(f"run is {run.status.value}; only a paused run can resume")
        self.store.set_run_status(run_id, RunStatus.QUEUED)
        recovery = dict(run.recovery or {})
        recovery["resumes"] = int(recovery.get("resumes", 0)) + 1
        recovery["last_resume_reason"] = reason
        self.store.set_run_recovery(run_id, recovery)
        self.store.append_event(
            run_id, "run.resumed", {"reason": reason}, actor={"type": "human", "id": "local"}
        )
        return self.store.get_run(run_id)

    def _exclusion_evidence(self, trial: Trial, reason: str, failure_class: FailureClass) -> Trial:
        artifact = self.artifacts.put_run_json(
            self.store,
            trial.run_id,
            {
                "trial_id": trial.trial_id,
                "task_id": trial.task_id,
                "model_id": trial.model_id,
                "reason": reason,
                "failure_class": failure_class.value,
                "recorded_at": now(),
            },
            trial_artifact_name(trial.trial_id, trial.attempts or 1, "exclusion.json"),
            kind="exclusion",
        )
        trial.evidence = {**dict(trial.evidence or {}), "exclusion": artifact.sha256}
        return trial

    def _dead_trial(self, trial: Trial, reason: str, failure_class: FailureClass) -> None:
        trial = self._exclusion_evidence(trial, reason, failure_class)
        trial.excluded = True
        trial.failure_class = failure_class
        trial.verdict = None
        trial.exclude_reason = reason
        self.store.set_trial_state(
            trial.trial_id,
            TrialState.DEAD,
            excluded=True,
            verdict=None,
            failure_class=failure_class,
            exclude_reason=reason,
            evidence=trial.evidence,
            verification=trial.verification,
        )
        lease = self.store.active_lease(trial.trial_id)
        if lease:
            self.store.release_lease(lease.lease_id, fence=lease.fence)
        self.store.append_event(
            trial.run_id,
            "trial.excluded",
            {"reason": reason, "failure_class": failure_class.value},
            trial_id=trial.trial_id,
        )

    def cancel(self, run_id: str, *, reason: str) -> Run:
        run = self.store.get_run(run_id)
        if run.status is RunStatus.CANCELLED:
            return run
        if run.status in {RunStatus.COMPLETED, RunStatus.FAILED}:
            raise Conflict(f"run is already {run.status.value}")
        ensure_run(run.status, RunStatus.CANCELLED)
        for trial in self.store.list_trials(run_id):
            if trial.state in {TrialState.VERDICT, TrialState.DEAD}:
                continue
            self._dead_trial(trial, f"run cancelled: {reason}", FailureClass.POLICY_BLOCKED)
        self.store.set_run_status(run_id, RunStatus.CANCELLED)
        recovery = dict(run.recovery or {})
        recovery["cancelled_reason"] = reason
        self.store.set_run_recovery(run_id, recovery)
        self.store.append_event(
            run_id, "run.cancelled", {"reason": reason}, actor={"type": "human", "id": "local"}
        )
        self.finalize(run_id)
        return self.store.get_run(run_id)

    def retry_trial(
        self,
        run_id: str,
        trial_id: str,
        *,
        reason: str,
        actor_id: str = "local",
        actor_type: str = "human",
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Run:
        run = self.store.get_run(run_id)
        trial = self.store.get_trial(trial_id)
        if trial.run_id != run_id:
            raise NotFound("trial does not belong to this run")
        if run.status is RunStatus.CANCELLED:
            raise Conflict("a cancelled run cannot retry a trial; start a new run")
        action_payload = dict(payload or {})
        actor = {"type": actor_type or "human", "id": actor_id or "local"}
        action = Action.create(
            run_id=run_id,
            type=ActionType.RESTART_TRIAL,
            actor=actor["type"],
            actor_id=actor["id"],
            reason=reason,
            trial_id=trial_id,
            task_id=trial.task_id,
            payload=action_payload,
        )
        action.status = ActionStatus.SUCCEEDED
        action.result = {"retried": True, "reason": reason}
        self.store.save_action(action)
        self.store.append_event(
            run_id, "action.proposed", action.to_dict(), trial_id=trial_id, actor=actor
        )
        self.store.requeue_trial(trial_id, reason=reason)
        self.store.update_action(action.action_id, status=ActionStatus.SUCCEEDED, result=action.result)
        self.store.append_event(
            run_id, "action.succeeded", action.to_dict(), trial_id=trial_id, actor=actor
        )
        if run.status in {RunStatus.COMPLETED, RunStatus.PAUSED}:
            self.store.set_run_status(run_id, RunStatus.QUEUED)
        self.store.append_event(
            run_id, "trial.requeued", {"reason": reason}, trial_id=trial_id, actor=actor
        )
        return self.store.get_run(run_id)

    def quarantine_task(
        self,
        run_id: str,
        task_id: str,
        *,
        reason: str,
        actor_id: str = "local",
        actor_type: str = "human",
        payload: Optional[Mapping[str, Any]] = None,
    ) -> Run:
        run = self.store.get_run(run_id)
        recovery = dict(run.recovery or {})
        quarantined = list(recovery.get("quarantined_tasks") or [])
        if task_id not in quarantined:
            quarantined.append(task_id)
        recovery["quarantined_tasks"] = quarantined
        self.store.set_run_recovery(run_id, recovery)
        action_payload = dict(payload or {})
        actor = {"type": actor_type or "human", "id": actor_id or "local"}
        action = Action.create(
            run_id=run_id,
            type=ActionType.QUARANTINE_TASK,
            actor=actor["type"],
            actor_id=actor["id"],
            reason=reason,
            task_id=task_id,
            payload=action_payload,
        )
        action.status = ActionStatus.SUCCEEDED
        action.result = {"quarantined": task_id}
        self.store.save_action(action)
        self.store.append_event(
            run_id, "action.succeeded", action.to_dict(), actor=actor
        )
        for trial in self.store.list_trials(run_id, task_id=task_id):
            if trial.state is TrialState.PENDING:
                self._dead_trial(
                    trial,
                    f"task quarantined: {reason}",
                    FailureClass.POLICY_BLOCKED,
                )
        return self.store.get_run(run_id)

    def enforce_deadline(self, run_id: str) -> Optional[Run]:
        run = self.store.get_run(run_id)
        if run.status not in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.PAUSED}:
            return run
        if not run.started_at and not run.created_at:
            return run
        base = float(run.started_at or run.created_at)
        deadline = base + float(run.spec.budget.max_wall_clock_s)
        if now() < deadline:
            return run
        reason = (
            f"BUDGET_EXHAUSTED: run wall-clock deadline exceeded "
            f"({int(run.spec.budget.max_wall_clock_s)}s)"
        )
        for trial in self.store.list_trials(run_id):
            if trial.state in {TrialState.VERDICT, TrialState.DEAD}:
                continue
            self._dead_trial(trial, reason, FailureClass.BUDGET_EXHAUSTED)
        action = Action.create(
            run_id=run_id,
            type=ActionType.KILL,
            actor="system",
            actor_id="guardian",
            reason=reason,
        )
        action.status = ActionStatus.SUCCEEDED
        action.result = {"reason": reason}
        self.store.save_action(action)
        self.store.append_event(run_id, "budget.killed", {"reason": reason})
        self.store.append_event(run_id, "action.succeeded", action.to_dict())
        self.store.set_run_status(run_id, RunStatus.CANCELLED)
        recovery = dict(run.recovery or {})
        recovery["deadline_exceeded"] = reason
        self.store.set_run_recovery(run_id, recovery)
        self.finalize(run_id)
        return self.store.get_run(run_id)

    # -- finalization -----------------------------------------------------

    def maybe_finalize(self, run_id: str) -> Optional[Run]:
        with self._lock(run_id):
            run = self.store.get_run(run_id)
            if run.status in {RunStatus.FAILED}:
                return run
            report = self.store.get_report(run_id)
            bundle = (run.recovery or {}).get("bundle") or {}
            complete = bool(report["md"]) and bool(bundle.get("path"))
            if run.status is RunStatus.CANCELLED:
                if run.finished_at and complete:
                    return run
            if run.status is RunStatus.PAUSED:
                # A paused run stays paused even if its in-flight trials finish.
                return run
            if not self.store.run_terminal(run_id):
                return run
            if run.status in {RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.PAUSED} or not complete:
                return self.finalize(run_id)
            return run

    def finalize(self, run_id: str) -> Run:
        """Seal a run that has no more work, exactly once across processes.

        ``_finalize_locks`` alone excludes threads of this interpreter.  The
        shipped shape can have more than one process pointed at the same home
        (a dashboard plus a CLI run, or two dashboards), and both can observe
        the last trial as terminal.  A cross-process file lock makes the whole
        export/verify/seal section single-flight; the run is re-read under it
        so a finalizer that waited returns the sealed run instead of exporting
        a second time.

        The terminal status is written only at the end, in the same UPDATE as
        the sealed report, summary and recovery, and it is derived from the
        summary that is actually sealed -- so ``runs.status`` and
        ``report_json->run->status`` cannot disagree.
        """
        # Read before either lock: a finalizer that waits and then sees the run
        # already sealed by someone else must not seal it again.
        before = self.store.get_run(run_id)
        with self._lock(run_id):
            with exclusive_file_lock(
                self.settings.home / "locks" / f"finalize-{run_id}.lock",
                what=f"finalize {run_id}",
            ):
                run = self.store.get_run(run_id)
                if self._sealed_while_waiting(before, run):
                    return run
                return self._finalize_locked(run_id)

    def _sealed_while_waiting(self, before: Run, after: Run) -> bool:
        """True when another finalizer sealed ``after`` while we waited.

        Re-finalizing a run on purpose (``benchy run verify`` after a missing
        manifest, the handoff repair path) starts from an already-terminal row
        and stays allowed; a status that moved from non-terminal to terminal
        while we were queued is the race, and the report is the proof that the
        other finalizer sealed it.
        """
        if before.status is after.status:
            return False
        if after.status not in {
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }:
            return False
        return bool(self.store.get_report(after.run_id).get("json"))

    def _finalize_locked(self, run_id: str) -> Run:
        run = self.store.get_run(run_id)
        if run.status is RunStatus.FAILED:
            return run
        target = (
            RunStatus.CANCELLED
            if run.status is RunStatus.CANCELLED
            else RunStatus.COMPLETED
        )
        # The run object handed to the report builder carries the status this
        # finalize is about to seal; only the last write below records it.
        sealed_run = replace(run, status=target)
        summary = build_summary(self.store, self.settings, sealed_run)
        markdown = render_markdown(summary, sealed_run)
        html_report = render_html(summary, markdown)
        from benchy.guardian import Guardian

        guardian = Guardian(self.settings, self.store)
        signals = guardian.observe(sealed_run)
        proposal = None
        tier_c_error = ""
        try:
            proposal = guardian.diagnose(sealed_run, signals)
        except Exception as exc:  # noqa: BLE001 - Tier C is proposal-only
            tier_c_error = f"{type(exc).__name__}: {exc}"[:500]
            self.store.append_event(
                run_id,
                "guardian.tier_c_failed",
                {"error": tier_c_error},
            )
        recovery = dict(self.store.get_run(run_id).recovery or {})
        recovery["guardian_tier_c"] = {
            "mode": "deterministic",
            "proposal": proposal.to_dict() if proposal is not None else None,
            "error": tier_c_error,
        }
        if proposal is not None:
            recovery["guardian_proposal"] = proposal.to_dict()
        self.store.set_run_recovery(run_id, recovery)
        summary["recovery"] = {
            **summary.get("recovery", {}),
            "guardian_signals": [signal.to_dict() for signal in signals],
            "guardian_tier_c": {
                "mode": "deterministic",
                "proposal": proposal.to_dict() if proposal is not None else None,
                "error": tier_c_error,
            },
        }
        try:
            bundle = self.evidence.export_bundle(run_id, summary, markdown, html_report)
            verification = self.evidence.verify_bundle(bundle, check_secrets=True)
            recovery["bundle"] = {
                "path": str(bundle),
                "verified": verification.ok,
                "errors": verification.errors,
                "digest": (verification.manifest or {}).get("digest", ""),
            }
            if not verification.ok:
                target = RunStatus.FAILED
        except Exception as exc:  # noqa: BLE001 - disclose, do not pretend
            recovery["bundle"] = {"path": "", "verified": False, "errors": [str(exc)]}
            target = RunStatus.FAILED
            self.store.append_event(run_id, "evidence.failed", {"error": str(exc)[:1000]})
        if target is RunStatus.FAILED and summary["run"]["status"] != target.value:
            # An evidence failure is a FAILED run in the store *and* in the
            # sealed report, or it is neither.
            summary["run"]["status"] = target.value
            markdown = render_markdown(summary, sealed_run)
            html_report = render_html(summary, markdown)
        recovery["finalized_at"] = now()
        summary["recovery"] = {**summary.get("recovery", {}), **recovery}
        # One UPDATE: status, report, summary and recovery land together, so a
        # reader can never see runs.status disagree with the sealed report.
        self.store.set_run_finalization(
            run_id,
            target,
            summary=summary,
            md=markdown,
            html=html_report,
            recovery=recovery,
        )
        self.store.append_event(
            run_id,
            "run.finished",
            {
                "status": self.store.get_run(run_id).status.value,
                "denominator": summary["denominator"],
                "cost": summary["cost"],
                "bundle": recovery.get("bundle", {}),
            },
        )
        return self.store.get_run(run_id)
