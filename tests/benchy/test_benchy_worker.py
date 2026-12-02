from __future__ import annotations

import threading
import time

import pytest

from benchy.states import RunStatus, TrialState


def _wait_until(predicate, timeout_s: float = 20.0, interval_s: float = 0.02):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError("condition not reached before timeout")


def _tracked_threads(worker):
    with worker._guard:
        return list(worker._inflight.values())


def test_reclaimed_trial_keeps_unwinding_attempt_thread_tracked(
    context, run_factory, monkeypatch
):
    """A requeued trial must not orphan the attempt that is still unwinding.

    Preemption (``benchy nodes preempt``) and worker restart both requeue a
    trial while its first attempt is still alive. The worker's next claim is
    for the same trial id, so an in-flight registry keyed by trial id alone
    lets the second attempt's thread overwrite the first: ``stop()`` then
    returns while the stale attempt still writes, and the capacity check
    undercounts. Simulated runtime, no Docker.
    """
    run = run_factory(tasks=["add-two-numbers"], concurrency={"max_trials": 2})
    entered = {1: threading.Event(), 2: threading.Event()}
    release = {1: threading.Event(), 2: threading.Event()}
    original = context.executor._run_simulated_agent

    def gated(group, gateway, task, trial, run_, model, attempt):
        number = int(attempt.attempt)
        gate = entered.get(number)
        if gate is not None and not gate.is_set():
            gate.set()
            assert release[number].wait(30), f"test never released attempt {number}"
            if number == 1:
                # The stale attempt takes a moment to unwind, so a stop()
                # that ignores it cannot accidentally outlive this window.
                time.sleep(0.5)
        return original(group, gateway, task, trial, run_, model, attempt)

    monkeypatch.setattr(context.executor, "_run_simulated_agent", gated)
    worker = context.worker
    worker.start()
    try:
        _wait_until(entered[1].is_set)
        trial = context.store.list_trials(run.run_id)[0]
        first = _wait_until(lambda: next(iter(_tracked_threads(worker)), None))
        assert first is not None

        # Requeue while the first attempt is still unwinding: the same durable
        # path a preempt request or a controller restart takes.
        requeued = context.store.revoke_active_leases(reason="preempted in test")
        assert [item["trial_id"] for item in requeued] == [trial.trial_id]
        assert requeued[0]["state"] == "PENDING"

        _wait_until(entered[2].is_set)
        second = _wait_until(
            lambda: next((t for t in _tracked_threads(worker) if t is not first), None)
        )
        assert second is not first
        # Both attempts are live right now, so both must be known.
        assert first in _tracked_threads(worker)
        assert second in _tracked_threads(worker)

        # Let the second attempt finish first. The reaper must not drop the
        # first attempt's entry just because the trial id is now idle.
        release[2].set()
        _wait_until(lambda: not second.is_alive())
        _wait_until(lambda: second not in _tracked_threads(worker))
        assert first.is_alive(), "the stale attempt should still be unwinding"
        assert first in _tracked_threads(worker)

        # stop() must join every live attempt thread, including the stale one.
        stopped = threading.Event()

        def stop_worker() -> None:
            worker.stop()
            stopped.set()

        stopper = threading.Thread(target=stop_worker, name="test-stop-worker")
        stopper.start()
        time.sleep(0.2)
        release[1].set()
        assert stopped.wait(30), "stop() did not return"
        stopper.join(timeout=5)
        assert not first.is_alive(), "stop() returned before the stale attempt finished"
        assert not second.is_alive()
    finally:
        release[1].set()
        release[2].set()
        worker.stop()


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


def test_worker_startup_accepts_full_fsdiff_checkpoints(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    checkpoint = context.store.latest_checkpoint(
        context.store.list_trials(run.run_id)[0].trial_id
    )
    assert checkpoint is not None
    assert checkpoint.workspace.get("kind") == "fsdiff"
    # A restarted worker validates (does not reject) the full checkpoint.
    context.worker._recovered = False
    result = context.worker.recover()
    validations = result["checkpoint_validations"][run.run_id]
    assert validations and all(item["ok"] for item in validations)
    kinds = [
        event.kind
        for event in context.store.list_events(run.run_id)
        if event.kind.startswith("checkpoint.")
    ]
    assert "checkpoint.accepted" in kinds
    assert "checkpoint.rejected" not in kinds


def test_cancel_writes_exclusion_evidence_and_a_report(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    context.runs.start(run.run_id)
    final = context.runs.cancel(run.run_id, reason="operator stopped it")
    assert final.status is RunStatus.CANCELLED
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.evidence.get("exclusion")
    report = context.store.get_report(run.run_id)["json"]
    assert report["integrity"]["all_terminal_trials_have_evidence"] is True


class _UnreachableGatewayGroup:
    """Stand-in agent group whose harness cannot reach the per-trial gateway."""

    driver = "process"
    group_id = "grp_unreachable"
    purpose = "agent"
    workspace = "/workspace"
    harness_dir = "/opt/benchy-harness"

    def __init__(self, error: str):
        self.error = error

    def exec(self, *args, **kwargs):
        from benchy.execution.base import ExecResult

        return ExecResult(exit_code=1, stdout="", stderr=self.error)


class _GatewayStub:
    base_url = "http://host.docker.internal:47123/v1"


def test_gateway_connection_error_is_infra_model_not_harness_crash(context, run_factory):
    from benchy.executor import InfraFailure
    from benchy.states import FailureClass

    run = run_factory(tasks=["write-greeting"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    manifest = context.store.get_harness(run.spec.harness_manifest_id)
    task = context.executor._task(trial)
    model = context.executor._model(run, trial)
    group = _UnreachableGatewayGroup("[Errno 101] Network is unreachable")
    try:
        context.executor._run_process_agent(
            group, _GatewayStub(), manifest, task, trial, run, model
        )
    except InfraFailure as exc:
        assert exc.failure_class is FailureClass.INFRA_MODEL
        assert exc.retryable is True
        assert "gateway route unreachable" in exc.reason
        assert exc.evidence and exc.evidence["route"].startswith("http://")
    else:
        raise AssertionError("expected a gateway route InfraFailure")


def test_gateway_network_error_is_retried_boundedly_then_excluded(context, run_factory):
    from benchy.states import FailureClass, TrialState

    run = run_factory(tasks=["write-greeting"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    for attempt in (1, 2, 3):
        claim = context.store.claim_next_trial(
            holder_id="w", node_id="node", ttl_s=10
        )
        assert claim is not None, f"missing claim for attempt {attempt}"
        assert claim.attempt.attempt == attempt
        context.executor._fences[trial.trial_id] = claim.lease.fence
        result = context.executor._handle_infra(
            claim,
            run,
            FailureClass.INFRA_MODEL,
            "gateway route unreachable at host.docker.internal:47123: "
            "[Errno 101] Network is unreachable",
            retryable=True,
        )
        if attempt < 3:
            assert result.state is TrialState.PENDING
            assert result.excluded is False
        else:
            assert result.state is TrialState.DEAD
            assert result.excluded is True
            assert result.failure_class is FailureClass.INFRA_MODEL
            assert result.exclude_reason.startswith("INFRA_MODEL:")
    actions = context.store.list_actions(run.run_id)
    assert sum(a.type.value == "RESTART_TRIAL" for a in actions) == 2
    assert any(a.type.value == "ESCALATE" for a in actions)
