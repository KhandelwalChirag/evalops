"""Instance recovery: worker crash/restart, lease expiry, CLI preemption.

Deterministic and offline: the simulated runtime still uses the real queue,
leases, store, checkpoints, and executor. No Docker daemon is required.

Issue #24 is covered here from both sides:

- a CLI preempt with a live worker must capture a real MID_TRIAL checkpoint
  through the durable preempt-request handshake and requeue with NODE_LOST;
- a CLI preempt with no live worker must say so explicitly (no silent
  "checkpointed"), requeue clean, and keep the trial auditable.
"""

from __future__ import annotations

import argparse
import json
import threading
import time

import pytest

from benchy.states import FailureClass, RunStatus, TrialState
from benchy.store import Store


def _wait_until(predicate, timeout_s: float = 20.0, interval_s: float = 0.02):
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval_s)
    raise AssertionError("condition not reached before timeout")


def _claim(context, *, holder_id: str = "worker_local_1", ttl_s: int = 60):
    claim = context.store.claim_next_trial(
        holder_id=holder_id, node_id="node_local_1", ttl_s=ttl_s
    )
    assert claim is not None
    context.store.set_trial_state(
        claim.trial.trial_id, TrialState.RUNNING, fence=claim.lease.fence
    )
    return claim


def _force_lease_expiry(context, lease_id: str) -> None:
    with context.store._tx() as c:  # noqa: SLF001 - deterministic clock control
        c.execute("UPDATE leases SET expires_at=0 WHERE lease_id=?", (lease_id,))


def _event_kinds(context, run_id: str) -> list[str]:
    return [event.kind for event in context.store.list_events(run_id, limit=2000)]


# ---------------------------------------------------------------------------
# Worker crash / restart and lease reclamation
# ---------------------------------------------------------------------------


def test_worker_restart_reclaims_lease_and_resumes_run(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    claim = _claim(context)

    result = context.worker.recover()

    assert result["revoked_leases"] == 1
    after = context.store.get_trial(trial.trial_id)
    assert after.state is TrialState.PENDING
    assert after.failure_class is FailureClass.LEASE_LOST
    assert after.excluded is False
    assert after.attempts == 1
    assert "restarting from a clean environment" in after.exclude_reason
    assert context.store.active_lease(trial.trial_id) is None

    kinds = _event_kinds(context, run.run_id)
    assert "trial.interrupted" in kinds
    assert "lease.expired" in kinds
    assert "run.resumed" in kinds
    recovered = [
        e for e in context.store.list_events("run_worker", kind="worker.recovered")
    ]
    assert recovered and recovered[-1].data["revoked_leases"] == 1

    audit = context.store.get_run(run.run_id).recovery["recovery_audit"]
    assert audit[-1]["trial_id"] == trial.trial_id
    assert audit[-1]["outcome"] == "requeued"
    assert audit[-1]["source"] == "worker_restart"

    context.worker.drain(timeout_s=30)
    final = context.store.get_trial(trial.trial_id)
    assert final.state is TrialState.VERDICT
    assert final.attempts == 2
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED
    assert claim.lease.fence >= 1


def test_restart_does_not_steal_another_workers_live_lease(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    _claim(context, holder_id="worker_other")

    result = context.worker.recover()

    assert result["revoked_leases"] == 0
    still = context.store.get_trial(trial.trial_id)
    assert still.state is TrialState.RUNNING
    assert context.store.active_lease(trial.trial_id) is not None
    assert "trial.interrupted" not in _event_kinds(context, run.run_id)


def test_expired_lease_requeues_then_resumes(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    claim = _claim(context, ttl_s=1)
    _force_lease_expiry(context, claim.lease.lease_id)

    expired = context.worker.expire_leases()
    assert [item["trial_id"] for item in expired] == [trial.trial_id]
    after = context.store.get_trial(trial.trial_id)
    assert after.state is TrialState.PENDING
    assert after.failure_class is FailureClass.LEASE_LOST
    assert after.excluded is False

    context.worker.drain(timeout_s=30)
    final = context.store.get_trial(trial.trial_id)
    assert final.state is TrialState.VERDICT
    assert final.attempts == 2
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED


def test_expired_lease_beyond_retry_budget_excludes_with_evidence(
    context, run_factory
):
    """No silent exclusions: a dead trial has evidence and a trial.excluded event."""
    run = run_factory(
        tasks=["add-two-numbers"], retries={"max_infra": 0}, start=True
    )
    trial = context.store.list_trials(run.run_id)[0]
    claim = _claim(context, ttl_s=1)
    _force_lease_expiry(context, claim.lease.lease_id)

    context.worker.expire_leases()

    dead = context.store.get_trial(trial.trial_id)
    assert dead.state is TrialState.DEAD
    assert dead.excluded is True
    assert dead.failure_class is FailureClass.LEASE_LOST
    assert "retry budget exhausted" in dead.exclude_reason
    assert dead.evidence.get("exclusion")
    assert context.artifacts.has(dead.evidence["exclusion"])
    kinds = _event_kinds(context, run.run_id)
    assert "trial.excluded" in kinds
    excluded = [
        e
        for e in context.store.list_events(run.run_id, kind="trial.excluded")
        if e.trial_id == trial.trial_id
    ]
    assert excluded and excluded[-1].data["failure_class"] == "LEASE_LOST"
    assert excluded[-1].data["evidence"] == dead.evidence["exclusion"]

    context.worker.drain(timeout_s=30)
    report = context.store.get_report(run.run_id)["json"]
    assert report["integrity"]["all_terminal_trials_have_evidence"] is True
    assert report["integrity"]["silent_exclusions"] == 0
    assert report["denominator"]["excluded"] == 1
    assert report["denominator"]["scored"] == 0


def test_recovery_is_idempotent_and_never_skips_completed_trials(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    claim = _claim(context)
    # A completed checkpoint from an earlier pass must be validated once only.
    context.worker.recover()

    first_kinds = _event_kinds(context, run.run_id)
    first_exclusions = first_kinds.count("trial.excluded")
    first_interrupts = first_kinds.count("trial.interrupted")
    first_checkpoints = first_kinds.count("checkpoint.accepted")
    assert first_checkpoints == 0  # no checkpoint captured before this point

    context.worker._recovered = False
    second = context.worker.recover()

    assert second["expired_leases"] == 0
    assert second["revoked_leases"] == 0
    second_kinds = _event_kinds(context, run.run_id)
    assert second_kinds.count("trial.excluded") == first_exclusions
    assert second_kinds.count("trial.interrupted") == first_interrupts
    assert context.store.get_trial(trial.trial_id).attempts == 1

    context.worker.drain(timeout_s=30)
    assert context.store.get_trial(trial.trial_id).state is TrialState.VERDICT
    assert claim.lease.lease_id


def test_restart_finalizes_a_run_that_crashed_before_finalize(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.state is TrialState.VERDICT
    attempts_before = trial.attempts

    # Simulate a controller that died after the last trial became terminal but
    # before finalize wrote the report and bundle.
    with context.store._tx() as c:  # noqa: SLF001 - simulation of a crash window
        c.execute(
            "UPDATE runs SET status='RUNNING', report_json='', report_md='', "
            "report_html='' WHERE run_id=?",
            (run.run_id,),
        )

    context.worker._recovered = False
    context.worker.recover()

    final = context.store.get_run(run.run_id)
    assert final.status is RunStatus.COMPLETED
    report = context.store.get_report(run.run_id)
    assert report["md"] and report["json"]
    assert (final.recovery or {}).get("bundle", {}).get("path")
    # The completed trial was not re-executed by recovery.
    after = context.store.get_trial(trial.trial_id)
    assert after.attempts == attempts_before
    assert after.state is TrialState.VERDICT


# ---------------------------------------------------------------------------
# Issue #24: CLI preemption of a live trial
# ---------------------------------------------------------------------------


def _gate_attempts(context, monkeypatch, numbers: tuple[int, ...] = (1, 2)):
    """Hold chosen attempts inside the agent so assertions read durable state.

    Attempt 1 is the preempted one (it must be live for the checkpoint).
    Attempt 2 is the worker's re-claim of the requeued trial; gating it keeps
    the requeue evidence on the trial row from being overwritten by the second
    attempt's own progress while the test reads it.
    """
    original = context.executor._run_simulated_agent
    entered = {number: threading.Event() for number in numbers}
    release = threading.Event()
    held: set[int] = set()
    lock = threading.Lock()

    def blocking(group, gateway, task, trial, run, model, attempt):
        number = int(attempt.attempt)
        gate = entered.get(number)
        with lock:
            hold = gate is not None and number not in held
            if hold:
                held.add(number)
        if gate is not None and hold:
            gate.set()
            assert release.wait(30), f"test never released attempt {number}"
        return original(group, gateway, task, trial, run, model, attempt)

    monkeypatch.setattr(context.executor, "_run_simulated_agent", blocking)
    return entered, release


def _run_cli_preempt(home, *, node: str = "node_local_1", timeout_s: float = 10.0):
    from benchy.providers_cli import cmd_nodes_preempt

    args = argparse.Namespace(
        node=node,
        reason="spot termination",
        json=True,
        checkpoint_timeout=timeout_s,
    )
    assert cmd_nodes_preempt(args) == 0


@pytest.fixture
def cli_preempt(context, monkeypatch):
    """Run the CLI handler with output captured and this home selected."""
    monkeypatch.setenv("BENCHY_HOME", str(context.settings.home))

    def run(*, timeout_s: float = 10.0) -> dict:
        import io
        from contextlib import redirect_stdout

        buffer = io.StringIO()
        with redirect_stdout(buffer):
            _run_cli_preempt(context.settings.home, timeout_s=timeout_s)
        return json.loads(buffer.getvalue())

    return run


def test_cli_preempt_with_live_worker_checkpoints_and_requeues(
    context, run_factory, monkeypatch, cli_preempt
):
    run = run_factory(tasks=["add-two-numbers"], concurrency={"max_trials": 1})
    entered, release = _gate_attempts(context, monkeypatch)
    context.worker.start()
    try:
        _wait_until(entered[1].is_set)
        trial = context.store.list_trials(run.run_id)[0]
        _wait_until(lambda: trial.trial_id in context.executor.live_trials())

        report = cli_preempt(timeout_s=10.0)

        assert report["checkpoint_mode"] == "cooperative"
        assert report["checkpointed"] == [trial.trial_id]
        assert report["requeued"] == [trial.trial_id]
        assert report["excluded"] == []
        assert report["checkpoint_failures"] == []
        assert report["checkpoint_unavailable"] == []

        checkpoint = context.store.latest_checkpoint(trial.trial_id)
        assert checkpoint is not None
        assert checkpoint.kind == "MID_TRIAL"
        assert checkpoint.resume_mode == "checkpoint_only"
        assert (checkpoint.workspace or {}).get("kind") == "fsdiff"
        request = context.store.list_preempt_requests(state="DONE")[-1]
        assert request["checkpoint_id"] == checkpoint.checkpoint_id

        # The requeue itself is durable before the CLI returns, so assert it on
        # immutable evidence: the first attempt is closed as INTERRUPTED /
        # NODE_LOST and the trial.requeued event carries the checkpoint id.
        requeued_events = [
            event
            for event in context.store.list_events(run.run_id, kind="trial.requeued")
            if event.trial_id == trial.trial_id
        ]
        assert requeued_events
        requeue = requeued_events[-1].data
        assert requeue["failure_class"] == "NODE_LOST"
        assert requeue["retryable"] is True
        assert requeue["checkpointed"] is True
        assert requeue["checkpoint_id"] == checkpoint.checkpoint_id
        preempted_attempt = [
            attempt
            for attempt in context.store.list_attempts(trial.trial_id)
            if attempt.attempt == 1
        ][-1]
        assert preempted_attempt.state == "INTERRUPTED"
        assert preempted_attempt.failure_class is FailureClass.NODE_LOST

        # The worker's re-claim of the requeued trial is asynchronous: wait for
        # the durable second attempt instead of assuming it already happened.
        # CI lost that race and read attempts == 1 straight after the CLI.
        _wait_until(entered[2].is_set)

        after = context.store.get_trial(trial.trial_id)
        assert after.state in {
            TrialState.PENDING,
            TrialState.PROVISIONING,
            TrialState.READY,
            TrialState.RUNNING,
        }
        assert after.failure_class is FailureClass.NODE_LOST
        assert after.excluded is False
        assert after.attempts == 2
        assert "checkpoint" in after.exclude_reason
        assert "mid-trial resume is not implemented" in after.exclude_reason
        lease = context.store.active_lease(trial.trial_id)
        assert lease is not None
        assert (lease.attempt, lease.fence) == (2, 2)

        kinds = _event_kinds(context, run.run_id)
        assert "node.preempt_checkpoint" in kinds
        assert "trial.requeued" in kinds
        assert "action.preempt" in kinds
        preempted = [
            e for e in context.store.list_events(run.run_id, kind="node.preempted")
        ]
        assert preempted and preempted[-1].data["checkpointed"] == [trial.trial_id]
        assert preempted[-1].data["checkpoint_mode"] == "cooperative"
    finally:
        release.set()
        context.worker.stop()

    # The requeued trial resumes and finishes; the fenced-out first attempt
    # cannot corrupt the verdict.
    context.worker.drain(timeout_s=40)
    final = context.store.get_trial(trial.trial_id)
    assert final.state is TrialState.VERDICT
    assert final.attempts == 2
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED
    # The MID_TRIAL checkpoint is retained as evidence of the preemption.
    checkpoints = context.store.list_checkpoints(run.run_id)
    assert any(c.kind == "MID_TRIAL" for c in checkpoints)


def test_cli_preempt_without_live_worker_discloses_no_checkpoint(
    context, run_factory, cli_preempt
):
    run = run_factory(tasks=["add-two-numbers"], start=True)
    trial = context.store.list_trials(run.run_id)[0]
    _claim(context)

    report = cli_preempt(timeout_s=0.4)

    assert report["checkpoint_mode"] == "cooperative"
    assert report["checkpointed"] == []
    assert report["requeued"] == [trial.trial_id]
    assert len(report["checkpoint_unavailable"]) == 1
    assert "no live worker captured a checkpoint" in report["checkpoint_unavailable"][0]
    assert context.store.latest_checkpoint(trial.trial_id) is None

    after = context.store.get_trial(trial.trial_id)
    assert after.state is TrialState.PENDING
    assert after.failure_class is FailureClass.NODE_LOST
    assert "no checkpoint captured" in after.exclude_reason
    assert context.store.active_lease(trial.trial_id) is None

    skipped = [
        e
        for e in context.store.list_events(run.run_id, kind="node.preempt_checkpoint")
    ]
    assert skipped and skipped[-1].data["outcome"] == "unavailable"
    assert context.store.list_preempt_requests(state="DONE") == []
    assert context.store.list_preempt_requests(state="EXPIRED")

    # Recovery still completes the measurement from a clean environment.
    context.worker.drain(timeout_s=30)
    final = context.store.get_trial(trial.trial_id)
    assert final.state is TrialState.VERDICT
    assert final.attempts == 2
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED


def test_preempt_beyond_retry_budget_excludes_with_evidence(context, run_factory):
    run = run_factory(
        tasks=["add-two-numbers"], retries={"max_infra": 0}, start=True
    )
    trial = context.store.list_trials(run.run_id)[0]
    claim = _claim(context)

    from benchy.nodes import LocalNodeManager

    from_nodes = Store(context.settings)
    try:
        manager = LocalNodeManager(store=from_nodes, auto_register_local=True)
        report = manager.preempt(
            "node_local_1", reason="capacity reclaim", checkpoint_timeout_s=0.3
        )
    finally:
        from_nodes.close()

    assert report.excluded == [trial.trial_id]
    assert report.requeued == []
    assert claim.lease.lease_id
    dead = context.store.get_trial(trial.trial_id)
    assert dead.state is TrialState.DEAD
    assert dead.excluded is True
    assert dead.failure_class is FailureClass.NODE_LOST
    assert dead.evidence.get("exclusion")
    assert context.artifacts.has(dead.evidence["exclusion"])
    assert "retry budget exhausted" in dead.exclude_reason
    excluded = [
        e for e in context.store.list_events(run.run_id, kind="trial.excluded")
    ]
    assert excluded and excluded[-1].trial_id == trial.trial_id
    assert excluded[-1].data["source"] == "node_preempt"

    context.worker.drain(timeout_s=30)
    report_json = context.store.get_report(run.run_id)["json"]
    assert report_json["integrity"]["all_terminal_trials_have_evidence"] is True
    assert report_json["denominator"]["excluded"] == 1
