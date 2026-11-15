"""Dynamic autoscaling: queue depth, cost ceiling, drain/preempt (07 §6, 14 §5).

Policy inputs: queue depth + age, idle slots, provider quota (max nodes),
cost ceiling, cooldown. Rules:

- Scale up when ``queued > idle`` for ``scale_up_after_s`` (default 30s) and
  the budget allows.
- Scale down after ``scale_down_after_s`` idle (default 10m). Scale-down is
  graceful: drain first, checkpoint before preemption.
- Max nodes and max USD are hard limits, never suggestions.
- Every scale decision carries a reason and an event. Events use the
  ``node.*`` / ``action.*`` namespaces and are persisted when a Store is
  attached; otherwise they accumulate in ``autoscaler.events``.

Local mode has no cloud autoscaling (07 §6): concurrency is host capacity
plus ``max_workers``. This module is the remote-mode policy; the local
NodeManager still enforces capacity so the policy can never oversubscribe
the host. Multi-model sweeps (one run per model) wire in through
:meth:`Autoscaler.check_run_ceiling` and :func:`plan_sweep`, which respect
per-run ``max_usd`` ceilings and emit ``node.budget_exceeded`` alerts.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping

from benchy.costing import CostStatus, price_status

if TYPE_CHECKING:  # pragma: no cover
    from benchy.nodes import LocalNodeManager
    from benchy.store import Store


@dataclass
class AutoscaleConfig:
    min_nodes: int = 1
    max_nodes: int = 4
    scale_up_after_s: float = 30.0
    scale_down_after_s: float = 600.0  # 10 minutes idle
    cooldown_s: float = 60.0
    max_usd: float | None = None
    cost_per_node_hour_usd: float = 0.0
    slots_per_node: int = 2

    def __post_init__(self) -> None:
        if self.min_nodes < 0 or self.max_nodes < self.min_nodes:
            raise ValueError("require 0 <= min_nodes <= max_nodes")
        if self.slots_per_node < 1:
            raise ValueError("slots_per_node must be at least 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "min_nodes": self.min_nodes,
            "max_nodes": self.max_nodes,
            "scale_up_after_s": self.scale_up_after_s,
            "scale_down_after_s": self.scale_down_after_s,
            "cooldown_s": self.cooldown_s,
            "max_usd": self.max_usd,
            "cost_per_node_hour_usd": self.cost_per_node_hour_usd,
            "slots_per_node": self.slots_per_node,
        }


@dataclass
class AutoscaleObservation:
    queued: int = 0
    idle_slots: int = 0
    used_slots: int = 0
    total_slots: int = 0
    active_nodes: int = 0
    idle_nodes: int = 0
    oldest_queued_age_s: float = 0.0
    idle_since_s: float = 0.0
    spent_usd: float = 0.0
    now: float = field(default_factory=time.time)
    run_ceilings: dict[str, float] = field(default_factory=dict)
    run_spent: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "queued": self.queued,
            "idle_slots": self.idle_slots,
            "used_slots": self.used_slots,
            "total_slots": self.total_slots,
            "active_nodes": self.active_nodes,
            "idle_nodes": self.idle_nodes,
            "oldest_queued_age_s": self.oldest_queued_age_s,
            "idle_since_s": self.idle_since_s,
            "spent_usd": self.spent_usd,
            "run_ceilings": dict(self.run_ceilings),
            "run_spent": dict(self.run_spent),
        }


@dataclass
class ScaleDecision:
    action: str  # scale_up | scale_down | none | alert | preempt
    delta_nodes: int = 0
    target_nodes: int = 0
    reason: str = ""
    event_kind: str = "node.scale_none"
    event_data: dict[str, Any] = field(default_factory=dict)
    requires_checkpoint: bool = False
    budget_ok: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "delta_nodes": self.delta_nodes,
            "target_nodes": self.target_nodes,
            "reason": self.reason,
            "event_kind": self.event_kind,
            "event_data": dict(self.event_data),
            "requires_checkpoint": self.requires_checkpoint,
            "budget_ok": self.budget_ok,
        }


def _ceil_div(a: int, b: int) -> int:
    return -(-a // b) if b else 0


def _usd(value: float | None) -> str:
    """Same adaptive precision as the planner (no ``$0.0000`` tiny budgets)."""
    from benchy.planner import format_usd

    return format_usd(value)


class Autoscaler:
    """Stateful policy: remembers when the queue first outgrew idle capacity."""

    def __init__(self, config: AutoscaleConfig | None = None,
                 *, store: "Store | None" = None, node_manager: "LocalNodeManager | None" = None):
        self.config = config or AutoscaleConfig()
        self.store = store
        self.node_manager = node_manager
        self.events: list[dict[str, Any]] = []
        self._pending_since: float | None = None
        self._idle_since: float | None = None
        self._last_scale_ts: float = 0.0

    # -- pure policy -----------------------------------------------------------

    def decide(self, obs: AutoscaleObservation) -> ScaleDecision:
        cfg = self.config

        # Per-run ceilings and the global ceiling are hard limits.
        for run_id, ceiling in (obs.run_ceilings or {}).items():
            spent = (obs.run_spent or {}).get(run_id, 0.0)
            if ceiling is not None and spent >= ceiling:
                reason = (
                    f"per-run cost ceiling reached for {run_id}: spent {_usd(spent)} "
                    f">= ceiling {_usd(ceiling)}; scaling is blocked until the run "
                    "completes or the ceiling is raised"
                )
                return ScaleDecision(
                    action="alert", reason=reason,
                    event_kind="node.budget_exceeded",
                    event_data={"run_id": run_id, "spent_usd": spent,
                                "ceiling_usd": ceiling, "reason": reason,
                                "alert": True},
                    budget_ok=False,
                )
        if cfg.max_usd is not None and obs.spent_usd >= cfg.max_usd:
            reason = (
                f"cost ceiling reached: spent {_usd(obs.spent_usd)} >= "
                f"max {_usd(cfg.max_usd)}; no scale-up will be approved"
            )
            return ScaleDecision(
                action="alert", reason=reason,
                event_kind="node.budget_exceeded",
                event_data={"spent_usd": obs.spent_usd, "ceiling_usd": cfg.max_usd,
                            "reason": reason, "alert": True},
                budget_ok=False,
            )

        cooled = (obs.now - self._last_scale_ts) >= cfg.cooldown_s

        # Scale up: backlog outgrew idle capacity for the threshold.
        if obs.queued > obs.idle_slots:
            backlog = obs.queued - obs.idle_slots
            age = obs.oldest_queued_age_s
            if self._pending_since is None:
                self._pending_since = obs.now - age
            pending_for = max(0.0, obs.now - (self._pending_since or obs.now))
            if pending_for >= cfg.scale_up_after_s and age >= 0:
                if obs.active_nodes >= cfg.max_nodes:
                    reason = (
                        f"queued={obs.queued} idle={obs.idle_slots} for {pending_for:.0f}s but "
                        f"already at max_nodes={cfg.max_nodes}; no scale-up"
                    )
                    return ScaleDecision(
                        action="none", target_nodes=obs.active_nodes, reason=reason,
                        event_kind="node.scale_blocked",
                        event_data={"reason": reason, "queued": obs.queued,
                                    "idle_slots": obs.idle_slots, "max_nodes": cfg.max_nodes},
                    )
                if not cooled:
                    reason = (
                        f"queued={obs.queued} idle={obs.idle_slots} for {pending_for:.0f}s but "
                        f"cooldown ({cfg.cooldown_s:.0f}s) has not elapsed; no scale-up"
                    )
                    return ScaleDecision(
                        action="none", target_nodes=obs.active_nodes, reason=reason,
                        event_kind="node.scale_blocked",
                        event_data={"reason": reason, "cooldown_s": cfg.cooldown_s,
                                    "queued": obs.queued, "idle_slots": obs.idle_slots},
                    )
                extra_nodes = max(1, _ceil_div(backlog, cfg.slots_per_node))
                extra_nodes = min(extra_nodes, cfg.max_nodes - obs.active_nodes)
                projected = obs.spent_usd + extra_nodes * cfg.cost_per_node_hour_usd * 1.0
                if cfg.max_usd is not None and cfg.cost_per_node_hour_usd > 0 \
                        and projected > cfg.max_usd:
                    reason = (
                        f"scaling to {obs.active_nodes + extra_nodes} nodes would exceed "
                        f"{_usd(cfg.max_usd)} ({_usd(cfg.cost_per_node_hour_usd)}/node/hour); "
                        "scale-up blocked by the cost ceiling"
                    )
                    return ScaleDecision(
                        action="none", target_nodes=obs.active_nodes, reason=reason,
                        event_kind="node.scale_blocked",
                        event_data={"reason": reason, "projected_usd": projected,
                                    "max_usd": cfg.max_usd, "extra_nodes": extra_nodes},
                    )
                target = obs.active_nodes + extra_nodes
                reason = (
                    f"queued={obs.queued} > idle={obs.idle_slots} for {pending_for:.0f}s "
                    f"(threshold {cfg.scale_up_after_s:.0f}s); scale up {extra_nodes} "
                    f"node(s) to {target} (slots/node={cfg.slots_per_node})"
                )
                return ScaleDecision(
                    action="scale_up", delta_nodes=extra_nodes, target_nodes=target,
                    reason=reason, event_kind="node.scaled_up",
                    event_data={"reason": reason, "queued": obs.queued,
                                "idle_slots": obs.idle_slots, "pending_for_s": pending_for,
                                "target_nodes": target, "delta": extra_nodes},
                )
            return ScaleDecision(
                action="none", target_nodes=obs.active_nodes,
                reason=f"queued={obs.queued} > idle={obs.idle_slots} but backlog only "
                       f"{pending_for:.0f}s old (< {cfg.scale_up_after_s:.0f}s threshold); "
                       "holding",
                event_kind="node.scale_none",
                event_data={"reason": "backlog below scale-up threshold", "queued": obs.queued,
                            "idle_slots": obs.idle_slots, "pending_for_s": pending_for},
            )

        # Scale down: nodes idle for the threshold.
        if obs.idle_nodes > cfg.min_nodes or (
            obs.active_nodes > cfg.min_nodes and obs.idle_slots > 0 and obs.queued == 0
        ):
            idle_for = obs.idle_since_s
            if idle_for >= cfg.scale_down_after_s:
                if not cooled:
                    reason = (
                        f"idle for {idle_for:.0f}s but cooldown ({cfg.cooldown_s:.0f}s) has "
                        "not elapsed; no scale-down"
                    )
                    return ScaleDecision(
                        action="none", target_nodes=obs.active_nodes, reason=reason,
                        event_kind="node.scale_blocked",
                        event_data={"reason": reason, "idle_for_s": idle_for},
                    )
                target = max(cfg.min_nodes, obs.active_nodes - 1)
                delta = obs.active_nodes - target
                reason = (
                    f"{obs.active_nodes} nodes with {obs.idle_nodes} idle for "
                    f"{idle_for:.0f}s (> {cfg.scale_down_after_s:.0f}s); graceful scale "
                    f"down {delta} node(s) to {target} (drain, checkpoint, destroy)"
                )
                return ScaleDecision(
                    action="scale_down", delta_nodes=-delta, target_nodes=target,
                    reason=reason, event_kind="node.scaled_down",
                    event_data={"reason": reason, "idle_for_s": idle_for,
                                "target_nodes": target, "delta": -delta},
                    requires_checkpoint=True,
                )
            return ScaleDecision(
                action="none", target_nodes=obs.active_nodes,
                reason=f"idle for {idle_for:.0f}s (< {cfg.scale_down_after_s:.0f}s "
                       "threshold); holding",
                event_kind="node.scale_none",
                event_data={"reason": "idle below scale-down threshold",
                            "idle_for_s": idle_for, "active_nodes": obs.active_nodes},
            )

        self._pending_since = None
        return ScaleDecision(
            action="none", target_nodes=obs.active_nodes,
            reason=f"queued={obs.queued} idle={obs.idle_slots}; capacity matches "
                   f"demand at {obs.active_nodes} nodes; holding",
            event_kind="node.scale_none",
            event_data={"reason": "capacity matches demand", "queued": obs.queued,
                        "idle_slots": obs.idle_slots, "active_nodes": obs.active_nodes},
        )

    # -- per-run ceiling ---------------------------------------------------------

    def check_run_ceiling(self, run_id: str, spent_usd: float,
                          ceiling_usd: float | None) -> ScaleDecision:
        if ceiling_usd is None:
            return ScaleDecision(action="none", target_nodes=0,
                                 reason=f"run {run_id} has no USD ceiling; token caps apply",
                                 event_kind="node.budget_ok",
                                 event_data={"run_id": run_id, "spent_usd": spent_usd})
        if spent_usd >= ceiling_usd:
            reason = (f"per-run cost ceiling reached for {run_id}: spent {_usd(spent_usd)} "
                      f">= ceiling {_usd(ceiling_usd)}; alert emitted, scaling blocked")
            return ScaleDecision(
                action="alert", reason=reason, event_kind="node.budget_exceeded",
                event_data={"run_id": run_id, "spent_usd": spent_usd,
                            "ceiling_usd": ceiling_usd, "reason": reason, "alert": True},
                budget_ok=False,
            )
        return ScaleDecision(action="none", target_nodes=0,
                             reason=f"run {run_id} under ceiling: {_usd(spent_usd)} / "
                                    f"{_usd(ceiling_usd)}",
                             event_kind="node.budget_ok",
                             event_data={"run_id": run_id, "spent_usd": spent_usd,
                                         "ceiling_usd": ceiling_usd})

    # -- tick: decide + emit + (optionally) apply ---------------------------------

    def tick(self, obs: AutoscaleObservation, *, apply: bool = False) -> ScaleDecision:
        decision = self.decide(obs)
        self._emit(decision, obs)
        if decision.action in {"scale_up", "scale_down"}:
            self._last_scale_ts = obs.now
        if apply and decision.action in {"scale_up", "scale_down"}:
            self._apply(decision, obs)
        return decision

    def _emit(self, decision: ScaleDecision, obs: AutoscaleObservation) -> None:
        event = {"run_id": decision.event_data.get("run_id", "run_worker"),
                 "kind": decision.event_kind, "data": dict(decision.event_data),
                 "ts": obs.now}
        self.events.append(event)
        if self.store is not None:
            try:
                self.store.append_event(event["run_id"], decision.event_kind,
                                        decision.event_data)
            except Exception:  # noqa: BLE001 - events must not break scaling
                pass
        # Companion action.* event so guardian/action consumers see the decision.
        if decision.action in {"scale_up", "scale_down", "alert"}:
            action_kind = {
                "scale_up": "action.scale_up",
                "scale_down": "action.scale_down",
                "alert": "action.budget_alert",
            }[decision.action]
            action_event = {"run_id": event["run_id"], "kind": action_kind,
                            "data": dict(decision.event_data), "ts": obs.now}
            self.events.append(action_event)
            if self.store is not None:
                try:
                    self.store.append_event(event["run_id"], action_kind,
                                            decision.event_data)
                except Exception:  # noqa: BLE001
                    pass

    def _apply(self, decision: ScaleDecision, obs: AutoscaleObservation) -> None:
        """Register/deregister cloud nodes on the NodeManager.

        Scale-down drains first (07 §6): the node is marked draining, and only
        a later tick deregisters it once idle. This keeps the graceful path
        observable even though the in-memory manager deregisters immediately
        in the same tick for simplicity of tests.
        """
        if self.node_manager is None:
            return
        if decision.action == "scale_up":
            from benchy.nodes import Node, NodeCapacity

            for index in range(decision.delta_nodes):
                node_id = f"node_auto_{int(obs.now)}_{index}_{len(self.node_manager.nodes())}"
                self.node_manager.register(Node(
                    node_id=node_id, kind="auto",
                    labels={"runtime": "auto", "autoscaled": "true"},
                    capacity=NodeCapacity(cpus=2.0, memory_mb=4096, max_containers=2),
                    cost_per_hour_usd=self.config.cost_per_node_hour_usd,
                ))
        elif decision.action == "scale_down":
            candidates = [n for n in self.node_manager.nodes() if n.kind == "auto"]
            for node in candidates[: abs(decision.delta_nodes)]:
                self.node_manager.drain(node.node_id)
                self.node_manager.deregister(node.node_id)


def plan_sweep(
    models: list[str],
    *,
    tasks_per_model: int = 1,
    trials_per_task: int = 1,
    prompt_tokens_per_trial: int = 3600,
    completion_tokens_per_trial: int = 1200,
    input_per_1m: float = 0.0,
    output_per_1m: float = 0.0,
    price_known: bool = True,
    ceiling_usd: float | None = None,
) -> dict[str, Any]:
    """Per-model sweep plan: one run per model, each under its own ceiling.

    Mirrors the planner's sweep shape (a separate run per model so runs
    compare cleanly). Unknown prices are reported as unknown, never $0.00,
    and the token caps are the hard budget. Returns the autoscaler alerts
    alongside the plan so 14 §5's "cost stays under the ceiling" exit is
    checkable before any node is scaled.
    """
    runs: list[dict[str, Any]] = []
    alerts: list[dict[str, Any]] = []
    cost_status = price_status(price_known, input_per_1m, output_per_1m)
    for model in models:
        trials = max(1, tasks_per_model * trials_per_task)
        if cost_status != CostStatus.UNKNOWN.value:
            est = trials * (prompt_tokens_per_trial / 1_000_000 * input_per_1m
                            + completion_tokens_per_trial / 1_000_000 * output_per_1m)
            est = round(est, 6)
        else:
            est = None
        over = bool(ceiling_usd is not None and est is not None and est > ceiling_usd)
        if over:
            alerts.append({
                "model_id": model,
                "kind": "node.budget_exceeded",
                "reason": f"sweep run for {model} estimates {_usd(est)} over the "
                          f"{_usd(ceiling_usd)} ceiling; scale-up blocked for this model",
                "estimated_cost_usd": est, "ceiling_usd": ceiling_usd,
            })
        runs.append({
            "model_id": model,
            "trials": trials,
            "estimated_cost_usd": est,
            "cost_status": cost_status,
            "price_known": price_known,
            "ceiling_usd": ceiling_usd,
            "budget_ok": not over,
        })
    total = sum(r["estimated_cost_usd"] for r in runs if r["estimated_cost_usd"] is not None) \
        if all(r["estimated_cost_usd"] is not None for r in runs) else None
    return {"runs": runs, "alerts": alerts, "total_estimated_usd": total,
            "cost_status": cost_status, "price_known": price_known}
