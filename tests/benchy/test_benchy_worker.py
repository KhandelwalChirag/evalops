from __future__ import annotations

import pytest

from benchy.states import RunStatus, TrialState


def test_drain_completes_and_resume_never_repeats(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    final = context.store.get_run(run.run_id)
    assert final.status is RunStatus.COMPLETED
    trials = context.store.list_trials(run.run_id)
    assert len(trials) == 1
    assert trials[0].attempts == 1
    # Starting a completed run again is refused; completed trials are never
    # re-executed by resume.
    with pytest.raises(Exception):
        context.runs.start(run.run_id)
    assert len(context.store.list_trials(run.run_id)) == 1
    assert context.store.get_trial(trials[0].trial_id).attempts == 1


def test_pause_stops_claims_and_resume_finishes(context, run_factory):
    run = run_factory(tasks=["add-two-numbers", "write-greeting"], concurrency={"max_trials": 1})
    context.runs.pause(run.run_id, reason="maintenance")
    assert context.store.get_run(run.run_id).status is RunStatus.PAUSED
    assert context.store.claim_next_trial(holder_id="w", node_id="node", ttl_s=5) is None
    context.runs.resume(run.run_id, reason="done")
    context.worker.drain(timeout_s=30)
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED


def test_worker_recovery_requeues_interrupted_trial(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], concurrency={"max_trials": 1})
    claim = context.store.claim_next_trial(holder_id="dead", node_id="node", ttl_s=5)
    assert claim
    context.store.set_trial_state(
        claim.trial.trial_id, TrialState.RUNNING, fence=claim.lease.fence
    )
    context.store.revoke_active_leases(reason="controller died")
    context.worker.drain(timeout_s=30)
    final = context.store.get_run(run.run_id)
    assert final.status is RunStatus.COMPLETED
    trial = context.store.get_trial(claim.trial.trial_id)
    assert trial.state is TrialState.VERDICT
    assert trial.attempts >= 2
    assert any(
        event.kind == "trial.interrupted"
        for event in context.store.list_events(run.run_id, trial_id=trial.trial_id)
    )


def test_corrupt_checkpoint_is_rejected_and_trial_restarts_clean(context, run_factory, frozen_harness):
    from benchy.domain import Checkpoint

    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    bad = Checkpoint.create(
        trial_id=trial.trial_id,
        run_id=run.run_id,
        attempt=1,
        env_digest="0" * 64,
        manifest_hash=frozen_harness.content_hash,
        kind="TRIAL_BOUNDARY",
        state={"phase": "VERDICT"},
        resume_mode="none",
    )
    context.store.save_checkpoint(bad)
    context.worker.drain(timeout_s=30)
    assert context.store.get_trial(trial.trial_id).verdict.value == "PASS"
    kinds = [e.kind for e in context.store.list_events(run.run_id, trial_id=trial.trial_id)]
    assert "checkpoint.rejected" in kinds
    assert "checkpoint.created" in kinds


def test_completed_trial_is_not_reexecuted_when_another_is_requeued(context, run_factory):
    run = run_factory(tasks=["add-two-numbers", "write-greeting"], concurrency={"max_trials": 1})
    context.worker.drain(timeout_s=30)
    trials = context.store.list_trials(run.run_id)
    assert all(t.state is TrialState.VERDICT for t in trials)
    first_attempts = {t.trial_id: t.attempts for t in trials}
    target = trials[0]
    context.runs.retry_trial(run.run_id, target.trial_id, reason="manual retry fixture")
    context.worker.drain(timeout_s=30)
    after = {t.trial_id: t.attempts for t in context.store.list_trials(run.run_id)}
    assert after[target.trial_id] == first_attempts[target.trial_id] + 1
    for trial_id, attempts in after.items():
        if trial_id != target.trial_id:
            assert attempts == first_attempts[trial_id]


def test_wall_clock_deadline_cancels_and_discloses(context, run_factory, monkeypatch):
    import time

    run = run_factory(tasks=["add-two-numbers"], start=True)
    monkeypatch.setattr("benchy.run_service.now", lambda: time.time() + 10_000)
    final = context.runs.enforce_deadline(run.run_id)
    assert final.status is RunStatus.CANCELLED
    trial = context.store.get_trial(context.store.list_trials(run.run_id)[0].trial_id)
    assert trial.excluded is True
    assert trial.failure_class.value == "BUDGET_EXHAUSTED"
    assert trial.evidence.get("exclusion")
    events = [event.kind for event in context.store.list_events(run.run_id)]
    assert "budget.killed" in events


def test_cancel_writes_exclusion_evidence_and_a_report(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    context.runs.start(run.run_id)
    final = context.runs.cancel(run.run_id, reason="operator stopped it")
    assert final.status is RunStatus.CANCELLED
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.evidence.get("exclusion")
    report = context.store.get_report(run.run_id)["json"]
    assert report["integrity"]["all_terminal_trials_have_evidence"] is True
