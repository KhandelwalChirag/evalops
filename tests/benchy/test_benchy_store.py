from __future__ import annotations

import json
import time

import pytest

from benchy.domain import Trial
from benchy.errors import Conflict
from benchy.states import TrialState


def test_event_store_is_monotonic_and_mirrored(settings, context):
    # Events do not require a runs row; a stream id is enough for evidence.
    e1 = context.store.append_event("run_eventtest", "run.created", {"n": 1})
    e2 = context.store.append_event("run_eventtest", "trial.state", {"to": "RUNNING"}, trial_id="trial_x")
    assert (e1.seq, e2.seq) == (1, 2)
    events = context.store.list_events("run_eventtest")
    assert [e.seq for e in events] == [1, 2]
    path = settings.run_events_path("run_eventtest")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["seq"] for line in lines] == [1, 2]


def test_idempotency_roundtrip_and_conflict(context):
    context.store.save_idempotent("k1", "runs", "hash-a", {"run_id": "run_a"}, status_code=201)
    found = context.store.get_idempotent("k1", "runs", "hash-a")
    assert found["body"]["run_id"] == "run_a"
    with pytest.raises(Conflict):
        context.store.get_idempotent("k1", "runs", "hash-b")


def test_lease_claim_fencing_and_requeue(context, run_factory, monkeypatch):
    run = run_factory(
        tasks=["add-two-numbers"],
        concurrency={"max_trials": 1, "max_per_node": 1},
    )
    claim = context.store.claim_next_trial(holder_id="w1", node_id="node", ttl_s=5)
    assert claim is not None
    assert claim.trial.state is TrialState.PROVISIONING
    # The run's max_trials=1 is respected: no second active trial.
    assert context.store.claim_next_trial(holder_id="w2", node_id="node", ttl_s=5) is None
    # A stale worker cannot write.
    assert context.store.set_trial_state(
        claim.trial.trial_id, TrialState.READY, fence=claim.lease.fence + 1
    ) is False
    assert context.store.set_trial_state(
        claim.trial.trial_id, TrialState.READY, fence=claim.lease.fence
    ) is True
    assert context.store.heartbeat(claim.lease.lease_id, claim.lease.fence, ttl_s=5)
    # Move the clock past TTL and let the reaper requeue the trial.
    future = time.time() + 100
    monkeypatch.setattr("benchy.store.now", lambda: future)
    expired = context.store.expire_leases(max_infra_retries=2)
    assert expired and expired[0]["trial_id"] == claim.trial.trial_id
    trial = context.store.get_trial(claim.trial.trial_id)
    assert trial.state is TrialState.PENDING
    attempts = context.store.list_attempts(trial.trial_id)
    assert attempts[-1].state == "INTERRUPTED"


def test_active_lease_revocation_requeues(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], concurrency={"max_trials": 1})
    claim = context.store.claim_next_trial(holder_id="w1", node_id="node", ttl_s=5)
    assert claim
    recovered = context.store.revoke_active_leases(reason="worker crashed")
    assert recovered
    assert context.store.get_trial(claim.trial.trial_id).state is TrialState.PENDING
    assert context.store.active_lease(claim.trial.trial_id) is None


def test_run_status_cannot_be_reused_with_different_measurement(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    other = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=run.spec.harness_manifest_id,
        arms=[{"benchmark_version_id": run.spec.arms[0].benchmark_version_id, "model_ids": ["mystery-model"]}],
        benchmark_version_id=run.spec.arms[0].benchmark_version_id,
        task_ids=["write-greeting"],
    )
    assert other.run_id != run.run_id


def test_run_id_is_stable_with_idempotency_key(context, run_factory, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    kwargs = dict(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
        idempotency_key="same-key",
    )
    first = context.runs.create(**kwargs)
    second = context.runs.create(**kwargs)
    assert first.run_id == second.run_id
    kwargs["task_ids"] = ["add-two-numbers"]
    with pytest.raises(Conflict):
        context.runs.create(**kwargs)
