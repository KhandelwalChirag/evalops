"""Handoff evaluation: repository in, measured run out — with repair.

The handoff service wires the v1 pieces into one call a user can make with
just a Git repository URL:

1. clone + exact-commit resolve (``OnboardingService.resolve_source``),
2. deterministic scan + typed-tool proposal + nine gates,
3. freeze the manifest (when requested and gated),
4. task health check for the benchmark version,
5. create → plan → start the run (immutable spec),
6. wait for the worker (drain when no worker is running),
7. execute guardian repair actions (bounded, audited),
8. finalize → verify the evidence bundle offline.

Repair policy (deterministic, audited, never mutates measurement):

- ``RESTART_TRIAL`` / ``REQUEUE``: requeue the trial in a fresh sandbox.
- ``REBUILD_ENV``: same, with the checkpoint invalidated (fresh env digest).
- ``QUARANTINE_TASK``: quarantine the task for the remainder of the run.
- ``RAISE_TIMEOUT``: record a raised wall-clock ceiling for the run
  (``recovery.timeout_extensions``); the deadline enforcer honors it.
- ``ESCALATE``: leave for a human; emitted as an action event only.
- ``PROPOSE_RECIPE_PATCH``: proposal-only — creates a ``Proposal`` and never
  applies it. Applying requires the human approve/reject endpoints.

Every repair action is a persisted ``Action`` with reason + audit events.
"""

from __future__ import annotations

import time
from typing import Any, Optional

from benchy.checkpointing import CheckpointManager
from benchy.context import AppContext
from benchy.domain import Action, Proposal
from benchy.errors import Conflict, NotFound
from benchy.hashing import now
from benchy.ids import new_id
from benchy.states import (
    ActionStatus,
    ActionType,
    ManifestStatus,
    RunStatus,
    TrialState,
)

AUTO_ACTIONS = frozenset(
    {
        ActionType.RESTART_TRIAL,
        ActionType.REBUILD_ENV,
        ActionType.RAISE_TIMEOUT,
        ActionType.REQUEUE,
        ActionType.QUARANTINE_TASK,
    }
)


class HandoffService:
    def __init__(self, context: AppContext):
        self.context = context
        self.checkpoints = CheckpointManager(context.store, context.artifacts)

    # -- evaluate ----------------------------------------------------------

    def evaluate(
        self,
        *,
        repo_url: str,
        commit: str = "",
        subdir: str = ".",
        benchmark_version_id: str = "",
        task_ids: list[str] | tuple[str, ...] = (),
        model_refs: list[str] | tuple[str, ...] = ("fixture-model",),
        benchmark_family: str = "terminal-bench",
        freeze: bool = True,
        trials_per_task: int = 1,
        budget: dict[str, Any] | None = None,
        verification_repeats: int = 2,
        metadata: dict[str, Any] | None = None,
        idempotency_key: str = "",
        wait: bool = True,
        timeout_s: float = 600.0,
    ) -> dict[str, Any]:
        store = self.context.store
        project = self.context.project
        source = self.context.onboarding.resolve_source(
            project_id=project.project_id,
            repo_url=repo_url,
            commit=commit,
            subdir=subdir,
        )
        agent_run, record = self.context.onboarding.start_scan(
            source_id=source.source_id, benchmark_family=benchmark_family
        )
        if record.status not in {ManifestStatus.GATED, ManifestStatus.FROZEN}:
            gates = (record.gate_report or {}).get("checks", [])
            failing = [c for c in gates if c.get("status") != "pass"]
            status = record.status.value
            raise Conflict(
                f"handoff blocked: harness is {status}; "
                + "; ".join(str(c.get("detail", "")) for c in failing)[:800]
            )
        harness = record
        if harness.status is ManifestStatus.GATED:
            if freeze:
                harness = self.context.onboarding.freeze(harness.manifest_id)
            else:
                raise Conflict("harness is gated but not frozen; pass freeze=True")
        bmv_id = benchmark_version_id or self._default_benchmark_version_id()
        task_list = list(task_ids)
        if not task_list:
            bmv = store.get_benchmark_version(bmv_id)
            task_list = list(bmv.task_ids)
        run = self.context.runs.create(
            project_id=project.project_id,
            harness_manifest_id=harness.manifest_id,
            arms=[
                {
                    "benchmark_version_id": bmv_id,
                    "model_ids": list(model_refs),
                }
            ],
            benchmark_version_id=bmv_id,
            task_ids=task_list,
            trials_per_task=int(trials_per_task),
            budget=budget,
            verification={"repeats": int(verification_repeats)},
            metadata=dict(metadata or {}),
            idempotency_key=idempotency_key,
        )
        plan = self.context.runs.plan(run.run_id)
        started = self.context.runs.start(run.run_id, reason="handoff evaluate")
        result: dict[str, Any] = {
            "source": source.to_dict(),
            "agent_run": agent_run.to_dict(),
            "harness": {
                "manifest_id": harness.manifest_id,
                "name": harness.name,
                "status": harness.status.value,
                "content_hash": harness.content_hash,
            },
            "plan": plan.to_dict(),
            "run": self._run_public(store.get_run(started.run_id)),
        }
        if wait:
            from benchy.demo import wait_for_run

            finished = wait_for_run(
                self.context, started.run_id, timeout_s=timeout_s
            )
            repair = self.repair_run(finished.run_id, auto=True)
            finished = store.get_run(finished.run_id)
            result["run"] = self._run_public(finished)
            result["repair"] = repair
            result["checkpoints"] = self.checkpoints.inventory(finished.run_id)
            result["report"] = store.get_report(finished.run_id)
            bundle_info = (finished.recovery or {}).get("bundle") or {}
            bundle_path = bundle_info.get("path") or ""
            verification: dict[str, Any] = {"ok": False, "errors": ["no bundle"]}
            if bundle_path:
                verified = self.context.evidence.verify_bundle(
                    bundle_path, check_secrets=True
                )
                verification = {
                    "ok": verified.ok,
                    "errors": verified.errors,
                    "warnings": verified.warnings,
                    "artifacts_checked": verified.artifacts_checked,
                }
            result["verification"] = verification
        return result

    def _default_benchmark_version_id(self) -> str:
        from benchy.benchmarks import ensure_builtins

        builtins = ensure_builtins(
            self.context.store,
            self.context.settings,
            self.context.project.project_id,
        )
        return builtins["terminal_bench"].benchmark_version_id

    def _run_public(self, run: Any) -> dict[str, Any]:
        from benchy.api import _run_public as api_run

        return api_run(self.context, run)

    # -- checkpoint inventory ----------------------------------------------

    def checkpoints_for_run(self, run_id: str) -> dict[str, Any]:
        run = self.context.store.get_run(run_id)
        return {
            "run_id": run.run_id,
            "status": run.status.value,
            "checkpoints": self.checkpoints.inventory(run_id),
            "trial_count": len(self.context.store.list_trials(run_id)),
        }

    def restore_preview(
        self, run_id: str, trial_id: str, *, baseline: dict[str, str] | None = None
    ) -> dict[str, Any]:
        """Validate and preview-restore a trial checkpoint (fail-closed)."""
        trial = self.context.store.get_trial(trial_id)
        if trial.run_id != run_id:
            raise NotFound("trial does not belong to this run")
        checkpoint = self.context.store.latest_checkpoint(trial_id)
        if checkpoint is None:
            raise NotFound("no checkpoint for this trial")
        validation = self.checkpoints.validate(
            checkpoint, trial.env_digest, trial.manifest_hash
        )
        preview: dict[str, Any] = {
            "checkpoint": checkpoint.to_dict(),
            "validation": validation.to_dict(),
            "restorable": bool(validation.ok),
        }
        if validation.ok:
            try:
                snapshot = self.checkpoints.restore_snapshot(
                    checkpoint, baseline or {}
                )
                preview["restored_files"] = sorted(snapshot.keys())
                preview["restored_count"] = len(snapshot)
            except ValueError as exc:
                preview["restorable"] = False
                preview["restore_error"] = str(exc)
        return preview

    # -- repair --------------------------------------------------------------

    def repair_run(self, run_id: str, *, auto: bool = True) -> dict[str, Any]:
        """Execute bounded guardian actions. Returns an audit summary."""
        store = self.context.store
        run = store.get_run(run_id)
        actions = store.list_actions(run_id)
        executed: list[dict[str, Any]] = []
        escalated: list[dict[str, Any]] = []
        for action in actions:
            if action.status not in {
                ActionStatus.PROPOSED,
                ActionStatus.APPROVED,
            }:
                continue
            outcome = self.execute_action(run, action, auto=auto)
            if outcome["status"] == "succeeded":
                executed.append(outcome)
            elif outcome["status"] == "escalated":
                escalated.append(outcome)
        store.append_event(
            run_id,
            "handoff.repair",
            {"executed": len(executed), "escalated": len(escalated)},
        )
        return {
            "run_id": run_id,
            "executed": executed,
            "escalated": escalated,
            "at": now(),
        }

    def execute_action(
        self, run: Any, action: Action, *, auto: bool = True
    ) -> dict[str, Any]:
        atype = action.type
        auto_approved = atype in AUTO_ACTIONS and auto
        if atype is ActionType.PROPOSE_RECIPE_PATCH:
            proposal_id = self._record_recipe_proposal(run, action)
            self._transition(
                run.run_id, action, ActionStatus.APPROVED,
                {"proposal_id": proposal_id, "proposal_only": True},
                reason="proposal recorded; applying requires human approval",
            )
            store_append = self.context.store.append_event
            store_append(
                run.run_id,
                "action.proposed",
                {
                    "action_id": action.action_id,
                    "type": atype.value,
                    "proposal_id": proposal_id,
                    "reason": action.reason,
                },
                trial_id=action.trial_id,
            )
            return {
                "action_id": action.action_id,
                "type": atype.value,
                "status": "succeeded",
                "result": {"proposal_id": proposal_id, "proposal_only": True},
            }
        if atype is ActionType.ESCALATE:
            self._transition(
                run.run_id, action, ActionStatus.APPROVED,
                {"escalated": True},
                reason="escalated to human queue",
            )
            return {
                "action_id": action.action_id,
                "type": atype.value,
                "status": "escalated",
                "result": {"escalated": True},
            }
        if not auto_approved:
            return {
                "action_id": action.action_id,
                "type": atype.value,
                "status": "escalated",
                "result": {"reason": "requires human approval"},
            }
        store = self.context.store
        trial_id = action.trial_id
        if atype in {ActionType.RESTART_TRIAL, ActionType.REQUEUE}:
            if not trial_id:
                return self._failed(action, "trial_id is required")
            trial = store.get_trial(trial_id)
            store.requeue_trial(trial_id, reason=f"repair {atype.value}: {action.reason}")
            if run.status is RunStatus.COMPLETED:
                store.set_run_status(run.run_id, RunStatus.QUEUED)
        elif atype is ActionType.REBUILD_ENV:
            if not trial_id:
                return self._failed(action, "trial_id is required")
            trial = store.get_trial(trial_id)
            # Fresh environment: the previous checkpoint must not be trusted.
            trial.env_digest = ""
            store.requeue_trial(trial_id, reason=f"repair REBUILD_ENV: {action.reason}")
            if run.status is RunStatus.COMPLETED:
                store.set_run_status(run.run_id, RunStatus.QUEUED)
        elif atype is ActionType.QUARANTINE_TASK:
            if not action.task_id:
                return self._failed(action, "task_id is required")
            self.context.runs.quarantine_task(
                run.run_id, action.task_id, reason=action.reason
            )
        elif atype is ActionType.RAISE_TIMEOUT:
            recovery = dict(run.recovery or {})
            extensions = list(recovery.get("timeout_extensions") or [])
            extensions.append(
                {
                    "action_id": action.action_id,
                    "reason": action.reason,
                    "at": now(),
                    "extra_seconds": int((action.payload or {}).get("extra_seconds", 300)),
                }
            )
            recovery["timeout_extensions"] = extensions
            store.set_run_recovery(run.run_id, recovery)
            store.append_event(
                run.run_id, "action.succeeded",
                {"action_id": action.action_id, "type": atype.value,
                 "timeout_extensions": len(extensions)},
            )
        elif atype in {ActionType.PAUSE, ActionType.KILL}:
            if atype is ActionType.PAUSE:
                self.context.runs.pause(run.run_id, reason=action.reason)
            else:
                self.context.runs.cancel(run.run_id, reason=action.reason)
        else:
            return self._failed(action, f"unsupported repair action {atype.value}")
        self._transition(
            run.run_id, action, ActionStatus.EXECUTING, {}, reason=action.reason
        )
        self._transition(
            run.run_id, action, ActionStatus.SUCCEEDED,
            {"ok": True}, reason=action.reason,
        )
        return {
            "action_id": action.action_id,
            "type": atype.value,
            "status": "succeeded",
            "result": {"ok": True},
        }

    def _record_recipe_proposal(self, run: Any, action: Action) -> str:
        payload = dict(action.payload or {})
        proposal = Proposal(
            proposal_id=new_id("prop"),
            agent_run_id="",
            kind="recipe_patch",
            payload={
                "action_id": action.action_id,
                "reason": action.reason,
                "requested": payload,
                "measurement_mutation": False,
            },
            confidence=0.0,
            evidence=list(action.evidence_refs or []),
            unresolved=["human review required before any recipe change"],
            status="PROPOSED",
            idempotency_key=f"recipe:{action.action_id}",
        )
        self.context.store.save_proposal(proposal)
        return proposal.proposal_id

    def _transition(
        self,
        run_id: str,
        action: Action,
        target: ActionStatus,
        result: dict[str, Any],
        *,
        reason: str,
    ) -> None:
        self.context.store.update_action(
            action.action_id, status=target.value, result=result
        )
        action.status = target
        action.result = result
        kind = "action.succeeded" if target is ActionStatus.SUCCEEDED else "action.proposed"
        self.context.store.append_event(
            run_id,
            kind,
            {
                "action_id": action.action_id,
                "type": action.type.value,
                "status": target.value,
                "reason": reason,
                "result": result,
            },
            trial_id=action.trial_id,
        )

    def _failed(self, action: Action, reason: str) -> dict[str, Any]:
        self.context.store.update_action(
            action.action_id,
            status=ActionStatus.FAILED.value,
            result={"ok": False, "reason": reason},
        )
        return {
            "action_id": action.action_id,
            "type": action.type.value,
            "status": "failed",
            "result": {"ok": False, "reason": reason},
        }

    def timeout_extension_seconds(self, run_id: str) -> int:
        run = self.context.store.get_run(run_id)
        recovery = run.recovery or {}
        total = 0
        for item in recovery.get("timeout_extensions") or []:
            try:
                total += int(item.get("extra_seconds", 0))
            except (TypeError, ValueError):
                continue
        return total
