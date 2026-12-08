"""Recovery audit helpers shared by the worker, node preemption, and the CLI.

The rule this module enforces: a trial only becomes terminal-excluded through
one path that always writes exclusion evidence, sets the failure class and
reason, and emits ``trial.excluded``. Lease expiry, worker restart, and node
preemption therefore cannot produce a silent exclusion.

Mid-trial resume is not implemented (see ``docs/LIMITS.md``). A captured
checkpoint is evidence of progress and a restorable workspace snapshot; the
trial still restarts from a clean environment. The requeue reason and the
recovery audit say exactly which of the two happened.
"""

from __future__ import annotations

from typing import Any, Optional

from benchy.artifacts import ArtifactStore, trial_artifact_name
from benchy.hashing import now
from benchy.states import FailureClass, TrialState
from benchy.store import Store


def record_exclusion(
    store: Store,
    artifacts: ArtifactStore,
    *,
    trial_id: str,
    reason: str,
    failure_class: FailureClass,
    run_id: Optional[str] = None,
    source: str = "recovery",
    extra: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Mark a trial DEAD + excluded with durable evidence and one audit event.

    Idempotent: re-running on an already excluded trial with identical reasons
    does not write a second exclusion artifact or a duplicate event. Returns
    the evidence mapping written on the trial (possibly empty when the trial
    was already terminal with different evidence).
    """
    trial = store.get_trial(trial_id)
    run = run_id or trial.run_id
    payload = {
        "trial_id": trial.trial_id,
        "task_id": trial.task_id,
        "model_id": trial.model_id,
        "reason": reason,
        "failure_class": failure_class.value,
        "source": source,
        "recorded_at": now(),
    }
    if extra:
        payload.update(extra)
    evidence = dict(trial.evidence or {})
    if (
        trial.state is TrialState.DEAD
        and trial.excluded
        and evidence.get("exclusion")
        and trial.exclude_reason == reason
        and trial.failure_class is failure_class
    ):
        return evidence
    artifact = artifacts.put_run_json(
        store,
        run,
        payload,
        trial_artifact_name(trial.trial_id, trial.attempts or 1, "exclusion.json"),
        kind="exclusion",
    )
    evidence["exclusion"] = artifact.sha256
    store.set_trial_state(
        trial.trial_id,
        TrialState.DEAD,
        excluded=True,
        verdict=None,
        failure_class=failure_class,
        exclude_reason=reason,
        evidence=evidence,
    )
    store.append_event(
        run,
        "trial.excluded",
        {
            "reason": reason,
            "failure_class": failure_class.value,
            "evidence": artifact.sha256,
            "source": source,
        },
        trial_id=trial.trial_id,
    )
    return evidence


def requeue_reason(
    *,
    cause: FailureClass,
    detail: str,
    node_id: str = "",
    attempt: int = 0,
    checkpointed: bool,
    checkpoint_id: str = "",
) -> str:
    """One honest sentence describing a requeue and its checkpoint status."""
    where = f" on node {node_id}" if node_id else ""
    if checkpointed:
        checkpoint = f" checkpoint {checkpoint_id}" if checkpoint_id else " a checkpoint"
        return (
            f"{cause.value}: {detail}{where};{checkpoint} captured at attempt "
            f"{attempt} (mid-trial resume is not implemented: restarting from a "
            "clean environment)"
        )
    return (
        f"{cause.value}: {detail}{where}; no checkpoint captured (no live worker "
        f"owns the sandbox at attempt {attempt}); restarting from a clean environment"
    )
