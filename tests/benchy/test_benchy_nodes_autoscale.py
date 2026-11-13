"""NodeManager + autoscaling tests (07 §2.2/§6, 14 §5).

Capacity decisions, drain/preempt with NODE_LOST, autoscaler scale
boundaries, cost ceilings, and event reasons. Fully offline: the local
NodeManager derives capacity from the host and the store fixtures run on
SQLite in tmp dirs.
"""

from __future__ import annotations

import argparse
import json

import pytest

from benchy.autoscaling import (
    AutoscaleConfig,
    AutoscaleObservation,
    Autoscaler,
    plan_sweep,
)
from benchy.config import Settings
from benchy.nodes import (
    LocalNodeManager,
    Node,
    NodeCapacity,
    NodeStatus,
    PlacementRequest,
    local_node_capacity,
)
from benchy.providers_cli import (
    cmd_autoscale_tick,
    cmd_nodes_drain,
    cmd_nodes_list,
    cmd_nodes_preempt,
)
from benchy.store import Store


def _small_node(node_id: str = "node_small", cpus: float = 2.0,
                memory_mb: int = 2048, containers: int = 2) -> Node:
    return Node(node_id=node_id, kind="local",
                labels={"runtime": "docker"},
                capacity=NodeCapacity(cpus=cpus, memory_mb=memory_mb,
                                      max_containers=containers))


# ---------------------------------------------------------------------------
# Local capacity + registry
# ---------------------------------------------------------------------------


def test_local_capacity_comes_from_host():
    capacity = local_node_capacity()
    assert capacity.cpus >= 1.0
    assert capacity.memory_mb >= 1024
    assert capacity.max_containers >= 1


def test_register_deregister_and_label_filter():
    manager = LocalNodeManager(auto_register_local=False)
    node = _small_node()
    manager.register(node)
    assert manager.nodes() == [node]
    assert manager.nodes(labels={"runtime": "docker"}) == [node]
    assert manager.nodes(labels={"runtime": "process"}) == []
    manager.deregister(node.node_id)
    assert manager.nodes() == []
    assert any(e["kind"] == "node.registered" for e in manager.events)
    assert any(e["kind"] == "node.deregistered" for e in manager.events)


# ---------------------------------------------------------------------------
# Capacity decisions: temporary vs impossible
# ---------------------------------------------------------------------------


def test_reserve_release_roundtrip():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node())
    placement = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_1",
                                                 needs=NodeCapacity(cpus=1.0, memory_mb=512,
                                                                    max_containers=1)))
    assert placement.node_id == "node_small"
    free = manager.free_capacity("node_small")
    assert free.cpus == 1.0
    assert free.memory_mb == 1536
    manager.release(placement)
    free_after = manager.free_capacity("node_small")
    assert free_after.cpus == 2.0


def test_no_room_right_now_is_temporary():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node(cpus=1.0, memory_mb=1024, containers=1))
    first = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_1",
                                             needs=NodeCapacity(cpus=1.0, memory_mb=512,
                                                                max_containers=1)))
    assert first.node_id == "node_small"
    decision = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_2",
                                                needs=NodeCapacity(cpus=1.0, memory_mb=512,
                                                                   max_containers=1)))
    assert decision.is_temporary
    assert decision.retry_after_s > 0
    assert "no room right now" in decision.reason
    assert decision.numbers


def test_larger_than_any_node_is_impossible_with_numbers():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node(cpus=2.0, memory_mb=2048, containers=2))
    decision = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_x",
                                                needs=NodeCapacity(cpus=64.0, memory_mb=131072,
                                                                   max_containers=8)))
    assert decision.is_impossible
    assert "64" in decision.reason and "131072" in decision.reason
    assert decision.numbers["requested"]["cpus"] == 64.0
    assert decision.numbers["total"]["cpus"] == 2.0


def test_no_matching_node_is_temporary():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node())
    decision = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_1",
                                                required_labels={"region": "nowhere"},
                                                needs=NodeCapacity(cpus=1.0, memory_mb=512)))
    assert decision.is_temporary


# ---------------------------------------------------------------------------
# Drain / heartbeat / gc
# ---------------------------------------------------------------------------


def test_drain_blocks_new_placements_but_releases_work():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node())
    held = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_1"))
    manager.drain("node_small")
    node = manager.nodes()[0]
    assert node.status is NodeStatus.DRAINING
    decision = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_2"))
    assert decision.is_temporary  # no room: the only node is draining
    manager.release(held)
    assert any(e["kind"] == "node.drained" for e in manager.events)


def test_stale_nodes_are_marked_down():
    manager = LocalNodeManager(auto_register_local=False)
    node = _small_node()
    node.last_heartbeat = 0.0
    manager.register(node)
    reaped = manager.sweep_stale(now=1000.0, stale_after_s=60.0)
    assert reaped == ["node_small"]
    assert manager.nodes()[0].status is NodeStatus.DOWN


def test_gc_is_safe_without_a_group_manager():
    manager = LocalNodeManager(auto_register_local=False)
    report = manager.gc()
    assert report.to_dict()["removed_groups"] >= 0


# ---------------------------------------------------------------------------
# Durable node registry: drain/placements survive a new manager/process
# ---------------------------------------------------------------------------


def test_drain_persists_across_manager_instances(context):
    store = context.store
    first = LocalNodeManager(store=store, auto_register_local=False)
    first.register(_small_node(node_id="node_persist"))
    placement = first.reserve(PlacementRequest(run_id="run_persist", trial_id="trial_persist"))
    assert placement.status == "RESERVED"
    first.drain("node_persist")

    second = LocalNodeManager(store=store, auto_register_local=False)
    node = next(n for n in second.nodes() if n.node_id == "node_persist")
    assert node.status is NodeStatus.DRAINING
    decision = second.reserve(PlacementRequest(run_id="run_persist", trial_id="trial_2"))
    assert decision.is_temporary
    assert any(p.placement_id == placement.placement_id for p in second._placements.values())
    second.release(placement)
    assert store.get_placement(placement.placement_id)["status"] == "RELEASED"


def test_cli_drain_persists_across_invocations(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BENCHY_HOME", str(tmp_path / "home"))
    args = argparse.Namespace(node="node_local_1", json=True)
    assert cmd_nodes_drain(args) == 0
    capsys.readouterr()

    assert cmd_nodes_list(argparse.Namespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    local = next(row for row in payload["nodes"] if row["node_id"] == "node_local_1")
    assert local["status"] == "draining"

    # The durable state is in the store, not just the last manager instance.
    store = Store(Settings.load(str(tmp_path / "home")))
    try:
        assert store.get_node("node_local_1")["status"] == "draining"
        assert len(store.list_nodes()) == 1
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Drain/preempt requeues with NODE_LOST (store-backed)
# ---------------------------------------------------------------------------


def test_preempt_requeues_with_node_lost(context, run_factory):
    store = context.store
    run = run_factory()
    trial = store.list_trials(run.run_id)[0]
    # The worker claims trials on node_local_1 by default; register our node
    # under a matching id so the preempt path finds the lease.
    manager = LocalNodeManager(auto_register_local=False, store=store)
    manager.register(_small_node(node_id="node_local_1"))
    claim = store.claim_next_trial(holder_id="worker_1", node_id="node_local_1", ttl_s=60)
    assert claim is not None and claim.trial.trial_id == trial.trial_id

    checkpointed: list[str] = []

    def checkpoint_fn(trial_id: str) -> bool:
        checkpointed.append(trial_id)
        return True

    report = manager.preempt("node_local_1", store=store,
                             checkpoint_fn=checkpoint_fn, reason="spot termination")
    assert report.requeued == [trial.trial_id]
    assert report.checkpointed == [trial.trial_id]
    after = store.get_trial(trial.trial_id)
    assert after.state.value == "PENDING"
    assert after.failure_class.value == "NODE_LOST"
    assert store.active_lease(trial.trial_id) is None
    kinds = [e.kind for e in store.list_events(run.run_id, limit=200)]
    assert "node.preempted" in kinds
    assert "trial.requeued" in kinds
    assert "action.preempt" in kinds
    # Checkpoint ran before the preempt (ordering guarantee).
    requeued_events = [e for e in store.list_events(run.run_id, limit=200)
                       if e.kind == "trial.requeued"]
    assert requeued_events[0].data["checkpointed"] is True


def test_preempt_without_store_releases_placements():
    manager = LocalNodeManager(auto_register_local=False)
    manager.register(_small_node())
    placement = manager.reserve(PlacementRequest(run_id="run_1", trial_id="trial_1"))
    report = manager.preempt("node_small", reason="test")
    assert report.released_placements == 1
    assert manager.free_capacity("node_small").cpus == 2.0


def test_preempt_uses_manager_checkpoint_hook(context, run_factory):
    store = context.store
    run = run_factory(tasks=["write-greeting"])
    trial = store.list_trials(run.run_id)[0]
    called: list[str] = []
    manager = LocalNodeManager(
        store=store, auto_register_local=False,
        checkpoint_fn=lambda trial_id: called.append(trial_id) or True,
    )
    manager.register(_small_node(node_id="node_local_1"))
    claim = store.claim_next_trial(holder_id="worker_1", node_id="node_local_1", ttl_s=60)
    assert claim is not None
    report = manager.preempt("node_local_1", reason="packed")
    assert report.checkpointed == [trial.trial_id]
    assert called == [trial.trial_id]
    assert report.requeued == [trial.trial_id]


def test_cli_preempt_requeues_active_lease_with_node_lost(
    context, run_factory, monkeypatch, capsys
):
    monkeypatch.setenv("BENCHY_HOME", str(context.settings.home))
    run = run_factory(tasks=["write-greeting"])
    trial = context.store.list_trials(run.run_id)[0]
    claim = context.store.claim_next_trial(
        holder_id="worker_1", node_id="node_local_1", ttl_s=60
    )
    assert claim is not None and claim.trial.trial_id == trial.trial_id

    args = argparse.Namespace(node="node_local_1", reason="spot termination", json=True)
    assert cmd_nodes_preempt(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["requeued"] == [trial.trial_id]

    after = context.store.get_trial(trial.trial_id)
    assert after.state.value == "PENDING"
    assert after.failure_class.value == "NODE_LOST"
    assert context.store.active_lease(trial.trial_id) is None
    events = context.store.list_events(run.run_id, limit=200)
    assert any(e.kind == "action.preempt" for e in events)


# ---------------------------------------------------------------------------
# Autoscaler policy
# ---------------------------------------------------------------------------


def test_autoscaler_scales_up_when_backlog_outgrows_idle():
    autoscaler = Autoscaler(AutoscaleConfig(max_nodes=4, scale_up_after_s=30.0))
    obs = AutoscaleObservation(queued=6, idle_slots=2, active_nodes=1,
                               oldest_queued_age_s=45.0, now=1000.0)
    decision = autoscaler.tick(obs)
    assert decision.action == "scale_up"
    assert decision.delta_nodes >= 1
    assert decision.target_nodes <= 4
    assert decision.reason
    assert decision.event_kind == "node.scaled_up"
    assert any(e["kind"] == "node.scaled_up" for e in autoscaler.events)
    assert any(e["kind"] == "action.scale_up" for e in autoscaler.events)


def test_autoscaler_holds_below_scale_up_threshold():
    autoscaler = Autoscaler(AutoscaleConfig(scale_up_after_s=30.0))
    obs = AutoscaleObservation(queued=6, idle_slots=2, active_nodes=1,
                               oldest_queued_age_s=5.0, now=1000.0)
    decision = autoscaler.decide(obs)
    assert decision.action == "none"


def test_autoscaler_blocked_at_max_nodes():
    autoscaler = Autoscaler(AutoscaleConfig(max_nodes=2, scale_up_after_s=30.0))
    obs = AutoscaleObservation(queued=8, idle_slots=0, active_nodes=2,
                               oldest_queued_age_s=60.0, now=1000.0)
    decision = autoscaler.decide(obs)
    assert decision.action == "none"
    assert "max_nodes" in decision.reason


def test_autoscaler_scales_down_after_ten_minutes_idle():
    autoscaler = Autoscaler(AutoscaleConfig(min_nodes=1, scale_down_after_s=600.0))
    obs = AutoscaleObservation(queued=0, idle_slots=4, active_nodes=3,
                               idle_nodes=2, idle_since_s=650.0, now=1000.0)
    decision = autoscaler.tick(obs)
    assert decision.action == "scale_down"
    assert decision.delta_nodes == -1
    assert decision.requires_checkpoint is True
    assert "idle" in decision.reason
    assert any(e["kind"] == "node.scaled_down" for e in autoscaler.events)


def test_autoscaler_never_scales_past_usd_ceiling():
    autoscaler = Autoscaler(AutoscaleConfig(max_usd=5.0, scale_up_after_s=30.0,
                                            cost_per_node_hour_usd=10.0))
    obs = AutoscaleObservation(queued=4, idle_slots=0, active_nodes=1,
                               oldest_queued_age_s=60.0, spent_usd=5.5, now=1000.0)
    decision = autoscaler.decide(obs)
    assert decision.action == "alert"
    assert decision.event_kind == "node.budget_exceeded"
    assert not decision.budget_ok
    assert decision.reason


def test_autoscaler_respects_per_run_ceilings():
    autoscaler = Autoscaler(AutoscaleConfig(scale_up_after_s=30.0))
    over = autoscaler.check_run_ceiling("run_1", 5.0, 5.0)
    assert over.action == "alert"
    assert over.event_kind == "node.budget_exceeded"
    under = autoscaler.check_run_ceiling("run_1", 1.0, 5.0)
    assert under.action == "none"
    assert under.budget_ok
    no_ceiling = autoscaler.check_run_ceiling("run_1", 999.0, None)
    assert no_ceiling.action == "none"


def test_sweep_plans_one_run_per_model_under_ceiling():
    plan = plan_sweep(["model-a", "model-b"], tasks_per_model=4,
                      input_per_1m=1.0, output_per_1m=2.0, ceiling_usd=0.01)
    assert len(plan["runs"]) == 2
    assert plan["runs"][0]["model_id"] == "model-a"
    assert plan["runs"][1]["model_id"] == "model-b"
    assert any(r["budget_ok"] is False for r in plan["runs"])
    assert plan["alerts"]
    assert all("node.budget_exceeded" == a["kind"] for a in plan["alerts"])

    unknown = plan_sweep(["model-x"], price_known=False)
    assert unknown["total_estimated_usd"] is None  # unknown, never $0.00


def test_autoscale_apply_registers_persistent_nodes(context):
    store = context.store
    manager = LocalNodeManager(store=store, auto_register_local=True)
    assert len(manager.nodes()) == 1
    autoscaler = Autoscaler(
        AutoscaleConfig(max_nodes=4, scale_up_after_s=30.0), node_manager=manager
    )
    obs = AutoscaleObservation(
        queued=10, idle_slots=0, active_nodes=len(manager.nodes()),
        oldest_queued_age_s=60.0, spent_usd=0.1, now=1000.0,
    )
    decision = autoscaler.tick(obs, apply=True)
    assert decision.action == "scale_up"
    assert decision.target_nodes == 4
    assert len(manager.nodes()) == 4

    # A new manager (the next CLI invocation/process) sees the applied nodes.
    reloaded = LocalNodeManager(store=store, auto_register_local=False)
    assert len(reloaded.nodes()) == 4
    assert len([n for n in reloaded.nodes() if n.kind == "auto"]) == 3


def test_cli_autoscale_apply_changes_persisted_node_set(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BENCHY_HOME", str(tmp_path / "home"))
    args = argparse.Namespace(
        queued=10, idle_slots=0, spent_usd=0.1, queued_age_s=60.0,
        idle_since_s=0.0, apply=True, json=True,
    )
    assert cmd_autoscale_tick(args) == 0
    capsys.readouterr()

    assert cmd_nodes_list(argparse.Namespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert len(payload["nodes"]) == 4
    assert len([row for row in payload["nodes"] if row["kind"] == "auto"]) == 3


def test_every_decision_carries_a_reason():
    autoscaler = Autoscaler(AutoscaleConfig(max_usd=1.0, scale_up_after_s=30.0))
    cases = [
        AutoscaleObservation(queued=0, idle_slots=2, active_nodes=1, now=1000.0),
        AutoscaleObservation(queued=8, idle_slots=0, active_nodes=1,
                             oldest_queued_age_s=60.0, now=1000.0),
        AutoscaleObservation(queued=0, idle_slots=4, active_nodes=3, idle_nodes=2,
                             idle_since_s=700.0, now=1000.0),
        AutoscaleObservation(queued=8, idle_slots=0, active_nodes=1,
                             oldest_queued_age_s=60.0, spent_usd=2.0, now=1000.0),
    ]
    for obs in cases:
        decision = autoscaler.decide(obs)
        assert decision.reason.strip(), decision.to_dict()
        assert decision.event_kind.startswith("node.")
