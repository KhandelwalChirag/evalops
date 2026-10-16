"""Episode records: every supervisor intervention, evidence-linked.

An episode is the unit of automation transparency (design doc §5 §1.7). The
post-run audit is built from these — never from an agent's self-report.
"""

from __future__ import annotations

import time

from evalops.core.events import EventLog
from evalops.supervisor.actions import Action, validate


def record_episode(
    events: EventLog,
    run_id: str,
    *,
    trigger: str,
    action: Action,
    status: str = "auto",
    evidence: dict | None = None,
) -> dict:
    validate(action)
    data = {
        "episode_ts": time.time(),
        "trigger": trigger,
        "action": action.type.value,
        "reason": action.reason,
        "task_id": action.task_id,
        "trial_id": action.trial_id,
        "status": status,
        "evidence": evidence or {},
    }
    events.append(run_id, "supervisor.episode", data, trial_id=action.trial_id)
    return data


def count_episodes(events: EventLog, action_type: str | None = None) -> int:
    episodes = events.of_kind("supervisor.episode")
    if action_type is None:
        return len(episodes)
    return sum(1 for e in episodes if e.data.get("action") == action_type)
