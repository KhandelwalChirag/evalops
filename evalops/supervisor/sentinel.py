"""Deterministic sentinel: the rules that protect a run.

Safety acts are deterministic and LLM-independent (design doc §5 §1.3). If the
supervisor agent is unavailable or misbehaving, the run still degrades to
safe-hold rather than chaos — the sentinel holds the safety verbs, and it is
just code, so it is testable.
"""

from __future__ import annotations

from dataclasses import dataclass

from evalops.supervisor.actions import Action, ActionType
from evalops.supervisor.digest import HeartbeatDigest


@dataclass
class SentinelConfig:
    max_same_cluster: int = 3          # same error signature repeated -> escalate
    max_task_infra_failures: int = 2   # -> quarantine the task
    budget_stop_ratio: float = 1.0     # spend >= budget * ratio -> kill


class Sentinel:
    def __init__(self, config: SentinelConfig | None = None):
        self.config = config or SentinelConfig()

    def evaluate(self, digest: HeartbeatDigest) -> list[Action]:
        actions: list[Action] = []
        seen: set[tuple[str, str | None]] = set()

        def add(action: Action) -> None:
            key = (action.type.value, action.task_id)
            if key not in seen:
                seen.add(key)
                actions.append(action)

        # 1. Budget kill-switch: deterministic, non-negotiable.
        if digest.budget >= 0 and digest.cost_spent >= digest.budget * self.config.budget_stop_ratio:
            add(
                Action(
                    ActionType.KILL,
                    f"budget exhausted: spent {digest.cost_spent:.4f} of {digest.budget:.2f}",
                    payload={"cost_spent": digest.cost_spent, "budget": digest.budget},
                )
            )

        # 2. Repeated identical infra signatures -> escalate (likely platform-level).
        for cluster in digest.error_clusters:
            if cluster.count >= self.config.max_same_cluster and cluster.failure_class.startswith("INFRA"):
                add(
                    Action(
                        ActionType.ESCALATE,
                        f"{cluster.count}x recurring infra signature: {cluster.signature}",
                        payload={"signature": cluster.signature, "count": cluster.count},
                    )
                )
                break  # one escalation per evaluation is enough signal

        # 3. A task with repeated infra failures -> quarantine, report it.
        for task_id, count in sorted(digest.task_infra_failures.items()):
            if count >= self.config.max_task_infra_failures:
                add(
                    Action(
                        ActionType.QUARANTINE_TASK,
                        f"{count} infra failures on {task_id}; excluded from the denominator",
                        task_id=task_id,
                    )
                )

        # 4. Suspect-task anomaly -> escalate for a health re-check.
        for anomaly in digest.anomalies:
            add(Action(ActionType.ESCALATE, anomaly, payload={"anomaly": anomaly}))

        return actions
