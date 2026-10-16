"""The capability lattice (design doc §4 §1).

The supervisor is not an agent with shell access. It may only emit typed,
allow-listed actions. Anything not in `ActionType` is structurally impossible
to express — the blast radius of a misbehaving supervisor is bounded by the
verbs it holds.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ActionType(str, Enum):
    NONE = "NONE"
    RESTART_TRIAL = "RESTART_TRIAL"
    REBUILD_ENV = "REBUILD_ENV"
    RAISE_TIMEOUT = "RAISE_TIMEOUT"
    REQUEUE = "REQUEUE"
    QUARANTINE_TASK = "QUARANTINE_TASK"
    ESCALATE = "ESCALATE"
    PAUSE = "PAUSE"
    KILL = "KILL"
    PROPOSE_RECIPE_PATCH = "PROPOSE_RECIPE_PATCH"  # never auto-applied


# Actions the orchestrator executes without human approval.
AUTONOMOUS = frozenset(
    {
        ActionType.RESTART_TRIAL,
        ActionType.REBUILD_ENV,
        ActionType.RAISE_TIMEOUT,
        ActionType.REQUEUE,
        ActionType.QUARANTINE_TASK,
        ActionType.ESCALATE,
        ActionType.PAUSE,
        ActionType.KILL,
    }
)

# Proposal-only actions. The orchestrator records them; a human (or a future
# gated pipeline) decides.
PROPOSAL_ONLY = frozenset({ActionType.PROPOSE_RECIPE_PATCH})

# There is deliberately no action type for "modify task", "edit verifier",
# "change tests", or "retry until pass". Those verbs do not exist.


@dataclass
class Action:
    type: ActionType
    reason: str
    task_id: str | None = None
    trial_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)


def validate(action: Action) -> None:
    if not isinstance(action.type, ActionType):
        raise ValueError(f"illegal action type: {action.type!r}")
    if action.type in AUTONOMOUS and action.type in PROPOSAL_ONLY:
        raise ValueError(f"action cannot be both autonomous and proposal-only: {action.type}")
    if not action.reason:
        raise ValueError("every action must carry a reason")
