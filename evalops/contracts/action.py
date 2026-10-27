"""Action and Event: every intervention is typed, attributable, and idempotent.

The event stream is the truth. An action is a command against it, executed by a
deterministic executor with a bounded verb set. LLM actors may propose only
escalations and recipe patches.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional, Protocol

from evalops.contracts.base import (
    ContractError,
    as_enum,
    check_schema,
    new_id,
    opt_dict,
    opt_list,
    opt_number,
    opt_str,
    reject_unknown,
    req_dict,
    req_int,
    req_str,
    require_prefix,
)
from evalops.contracts.enums import ActionStatus, ActionType


ACTOR_TYPES = frozenset({"system", "rule", "agent", "human"})

AUTONOMOUS = frozenset(
    {
        ActionType.NONE,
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

PROPOSAL_ONLY = frozenset({ActionType.PROPOSE_RECIPE_PATCH})


@dataclass(frozen=True)
class EventActor:
    type: str
    id: str

    def __post_init__(self) -> None:
        if self.type not in ACTOR_TYPES:
            raise ContractError(f"event.actor.type: expected one of {sorted(ACTOR_TYPES)}")
        if not self.id:
            raise ContractError("event.actor.id: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {"type": self.type, "id": self.id}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "actor") -> "EventActor":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"type", "id"}, where)
        return cls(type=req_str(data, "type", where), id=req_str(data, "id", where))


@dataclass(frozen=True)
class Event:
    seq: int
    run_id: str
    kind: str
    actor: EventActor = field(default_factory=lambda: EventActor("system", "contract"))
    data: dict[str, Any] = field(default_factory=dict)
    trial_id: Optional[str] = None
    node_id: Optional[str] = None
    ts: float = field(default_factory=time.time)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"event: unsupported schema_version {self.schema_version}")
        if self.seq < 1:
            raise ContractError("event.seq: must be positive")
        require_prefix(self.run_id, "run", "event.run_id")
        if self.trial_id is not None:
            require_prefix(self.trial_id, "trial", "event.trial_id")
        if self.node_id is not None:
            require_prefix(self.node_id, "node", "event.node_id")
        if not self.kind:
            raise ContractError("event.kind: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seq": self.seq,
            "ts": self.ts,
            "event_id": self.event_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "node_id": self.node_id,
            "kind": self.kind,
            "actor": self.actor.to_dict(),
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "event") -> "Event":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "seq",
                "ts",
                "event_id",
                "run_id",
                "trial_id",
                "node_id",
                "kind",
                "actor",
                "data",
            },
            where,
        )
        return cls(
            seq=req_int(data, "seq", where),
            ts=opt_number(data, "ts", time.time(), where),
            event_id=opt_str(data, "event_id", new_id("evt"), where),
            run_id=req_str(data, "run_id", where),
            trial_id=(data.get("trial_id") or None),
            node_id=(data.get("node_id") or None),
            kind=req_str(data, "kind", where),
            actor=EventActor.from_dict(req_dict(data, "actor", where), f"{where}.actor"),
            data=opt_dict(data, "data", where),
        )


class EventStore(Protocol):
    """Durable append-only event stream. JSONL is one implementation."""

    def append(
        self,
        run_id: str,
        kind: str,
        data: Optional[dict[str, Any]] = None,
        *,
        trial_id: Optional[str] = None,
        node_id: Optional[str] = None,
        actor: Optional[EventActor] = None,
    ) -> Event: ...

    def read_all(self) -> list[Event]: ...

    def for_trial(self, trial_id: str) -> list[Event]: ...

    def of_kind(self, kind: str) -> list[Event]: ...

    def trial_state(self, trial_id: str) -> Optional[str]: ...


@dataclass
class Action:
    run_id: str
    type: ActionType
    actor: EventActor
    reason: str
    action_id: str = field(default_factory=lambda: new_id("act"))
    trial_id: Optional[str] = None
    task_id: Optional[str] = None
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    status: ActionStatus = ActionStatus.PROPOSED
    result: Optional[dict[str, Any]] = None
    evidence_refs: list[str] = field(default_factory=list)
    episode_id: str = ""
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"action: unsupported schema_version {self.schema_version}")
        require_prefix(self.run_id, "run", "action.run_id")
        if self.trial_id is not None:
            require_prefix(self.trial_id, "trial", "action.trial_id")
        if not self.reason:
            raise ContractError("action.reason: every action must carry a reason")
        if self.status in {ActionStatus.SUCCEEDED, ActionStatus.FAILED, ActionStatus.REJECTED}:
            if self.result is None:
                raise ContractError(f"action.result: required when status is {self.status.value}")

    @classmethod
    def propose(
        cls,
        *,
        run_id: str,
        type: ActionType,
        actor: EventActor,
        reason: str,
        trial_id: Optional[str] = None,
        task_id: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
        evidence_refs: Optional[list[str]] = None,
        episode_id: str = "",
    ) -> "Action":
        return cls(
            run_id=run_id,
            type=type,
            actor=actor,
            reason=reason,
            trial_id=trial_id,
            task_id=task_id,
            payload=dict(payload or {}),
            evidence_refs=list(evidence_refs or []),
            episode_id=episode_id,
        )

    @property
    def is_autonomous(self) -> bool:
        return self.type in AUTONOMOUS

    @property
    def is_proposal_only(self) -> bool:
        return self.type in PROPOSAL_ONLY

    def assert_llm_can_propose(self) -> None:
        if self.actor.type == "agent" and self.type not in PROPOSAL_ONLY:
            raise ContractError(
                f"LLM actor may only propose {sorted(t.value for t in PROPOSAL_ONLY)}; "
                f"got {self.type.value}"
            )

    def approve(self) -> None:
        if self.status is not ActionStatus.PROPOSED:
            raise ContractError(f"cannot approve action in {self.status.value} state")
        self.status = ActionStatus.APPROVED

    def reject(self, reason: str) -> None:
        if self.status is not ActionStatus.PROPOSED:
            raise ContractError(f"cannot reject action in {self.status.value} state")
        if not reason:
            raise ContractError("action rejection needs a reason")
        self.status = ActionStatus.REJECTED
        self.result = {"reason": reason}

    def start(self) -> None:
        if self.status is not ActionStatus.APPROVED:
            raise ContractError(f"cannot execute action in {self.status.value} state")
        self.status = ActionStatus.EXECUTING

    def succeed(self, result: Optional[dict[str, Any]] = None) -> None:
        if self.status is not ActionStatus.EXECUTING:
            raise ContractError(f"cannot succeed action in {self.status.value} state")
        self.status = ActionStatus.SUCCEEDED
        self.result = dict(result or {})

    def fail(self, result: Optional[dict[str, Any]] = None) -> None:
        if self.status is not ActionStatus.EXECUTING:
            raise ContractError(f"cannot fail action in {self.status.value} state")
        self.status = ActionStatus.FAILED
        self.result = dict(result or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "action_id": self.action_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "task_id": self.task_id,
            "type": self.type.value,
            "actor": self.actor.to_dict(),
            "reason": self.reason,
            "payload": dict(self.payload),
            "created_at": self.created_at,
            "status": self.status.value,
            "result": self.result,
            "evidence_refs": list(self.evidence_refs),
            "episode_id": self.episode_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "action") -> "Action":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "action_id",
                "run_id",
                "trial_id",
                "task_id",
                "type",
                "actor",
                "reason",
                "payload",
                "created_at",
                "status",
                "result",
                "evidence_refs",
                "episode_id",
            },
            where,
        )
        result = data.get("result")
        if result is not None and not isinstance(result, dict):
            raise ContractError(f"{where}.result: expected object or null")
        return cls(
            action_id=opt_str(data, "action_id", new_id("act"), where),
            run_id=req_str(data, "run_id", where),
            trial_id=(data.get("trial_id") or None),
            task_id=(data.get("task_id") or None),
            type=as_enum(ActionType, req_str(data, "type", where), f"{where}.type"),
            actor=EventActor.from_dict(req_dict(data, "actor", where), f"{where}.actor"),
            reason=req_str(data, "reason", where),
            payload=opt_dict(data, "payload", where),
            created_at=opt_number(data, "created_at", time.time(), where),
            status=as_enum(ActionStatus, data.get("status", ActionStatus.PROPOSED.value), f"{where}.status"),
            result=(dict(result) if result is not None else None),
            evidence_refs=[str(x) for x in opt_list(data, "evidence_refs", where)],
            episode_id=opt_str(data, "episode_id", "", where),
        )


class ActionExecutor(Protocol):
    def execute(self, action: Action) -> Action: ...


class ActionLedger:
    """Reference executor: idempotent by action_id, with explicit transitions.

    The real executor will call the queue/node manager; this class exists so the
    contract is testable and so the transition rules live in one place.
    """

    def __init__(self) -> None:
        self._done: dict[str, Action] = {}

    def execute(self, action: Action, handler: Callable[[Action], dict[str, Any]]) -> Action:
        if action.action_id in self._done:
            return self._done[action.action_id]
        if action.status is ActionStatus.PROPOSED:
            action.approve()
        if action.status is ActionStatus.APPROVED:
            action.start()
        if action.status is not ActionStatus.EXECUTING:
            self._done[action.action_id] = action
            return action
        try:
            result = handler(action)
            action.succeed(result)
        except Exception as exc:  # noqa: BLE001 - the ledger records the failure
            action.fail({"error": str(exc)})
        self._done[action.action_id] = action
        return action
