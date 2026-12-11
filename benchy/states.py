"""State machines. Every transition goes through ``ensure``; illegal edges raise.

No caller is allowed to assign a status directly. This is the single validator
required by the domain contract (03-domain-model.md §3).
"""

from __future__ import annotations

from enum import Enum

from benchy.errors import IllegalTransition


class StrEnum(str, Enum):
    def __str__(self) -> str:  # pragma: no cover - display only
        return self.value


class RunStatus(StrEnum):
    DRAFT = "DRAFT"
    PLANNED = "PLANNED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class TrialState(StrEnum):
    PENDING = "PENDING"
    PROVISIONING = "PROVISIONING"
    READY = "READY"
    RUNNING = "RUNNING"
    COLLECTING = "COLLECTING"
    VERIFYING = "VERIFYING"
    VERDICT = "VERDICT"
    INFRA_FAILED = "INFRA_FAILED"
    DEAD = "DEAD"


class AttemptState(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    INTERRUPTED = "INTERRUPTED"


class GroupState(StrEnum):
    REQUESTED = "REQUESTED"
    RESERVED = "RESERVED"
    CREATING = "CREATING"
    PROVISIONING = "PROVISIONING"
    READY = "READY"
    RUNNING = "RUNNING"
    COLLECTING = "COLLECTING"
    DESTROYING = "DESTROYING"
    DESTROYED = "DESTROYED"
    FAILED = "FAILED"


class LeaseStatus(StrEnum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class ActionStatus(StrEnum):
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"


class ActionType(StrEnum):
    NONE = "NONE"
    RESTART_TRIAL = "RESTART_TRIAL"
    REBUILD_ENV = "REBUILD_ENV"
    RAISE_TIMEOUT = "RAISE_TIMEOUT"
    REQUEUE = "REQUEUE"
    QUARANTINE_TASK = "QUARANTINE_TASK"
    ESCALATE = "ESCALATE"
    PAUSE = "PAUSE"
    KILL = "KILL"
    PROPOSE_RECIPE_PATCH = "PROPOSE_RECIPE_PATCH"
    # Human-facing alias; normalised to RESTART_TRIAL before persistence.
    RETRY_TRIAL = "RETRY_TRIAL"


class Verdict(StrEnum):
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"


class FailureClass(StrEnum):
    NONE = "NONE"
    MODEL_FAIL = "MODEL_FAIL"
    TASK_FLAKY = "TASK_FLAKY"
    VERIFIER_UNSTABLE = "VERIFIER_UNSTABLE"
    INFRA_ENV = "INFRA_ENV"
    INFRA_SANDBOX = "INFRA_SANDBOX"
    INFRA_MODEL = "INFRA_MODEL"
    HARNESS_CRASH = "HARNESS_CRASH"
    HARNESS_TREE_MUTATED = "HARNESS_TREE_MUTATED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    SETUP_BUDGET = "SETUP_BUDGET"
    POLICY_BLOCKED = "POLICY_BLOCKED"
    CHECKPOINT_FAILED = "CHECKPOINT_FAILED"
    LEASE_LOST = "LEASE_LOST"
    NODE_LOST = "NODE_LOST"
    UNSUPPORTED = "UNSUPPORTED"


class ManifestStatus(StrEnum):
    DRAFT = "draft"
    PROPOSED = "proposed"
    GATED = "gated"
    FROZEN = "frozen"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"
    UNSUPPORTED = "unsupported"


class ProposalStatus(StrEnum):
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    APPLIED = "APPLIED"


class AgentRunStatus(StrEnum):
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"
    BLOCKED = "BLOCKED"


RUN_TRANSITIONS: dict[RunStatus, frozenset[RunStatus]] = {
    RunStatus.DRAFT: frozenset({RunStatus.PLANNED, RunStatus.CANCELLED}),
    RunStatus.PLANNED: frozenset({RunStatus.QUEUED, RunStatus.CANCELLED, RunStatus.DRAFT}),
    RunStatus.QUEUED: frozenset({RunStatus.RUNNING, RunStatus.PAUSED, RunStatus.CANCELLED, RunStatus.FAILED}),
    RunStatus.RUNNING: frozenset(
        {RunStatus.PAUSED, RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
    ),
    RunStatus.PAUSED: frozenset({RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED}),
    RunStatus.COMPLETED: frozenset(),
    RunStatus.FAILED: frozenset(),
    RunStatus.CANCELLED: frozenset(),
}

TRIAL_TRANSITIONS: dict[TrialState, frozenset[TrialState]] = {
    TrialState.PENDING: frozenset({TrialState.PROVISIONING, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.PROVISIONING: frozenset(
        {TrialState.READY, TrialState.INFRA_FAILED, TrialState.DEAD, TrialState.PENDING}
    ),
    TrialState.READY: frozenset({TrialState.RUNNING, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.RUNNING: frozenset({TrialState.COLLECTING, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.COLLECTING: frozenset({TrialState.VERIFYING, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.VERIFYING: frozenset({TrialState.VERDICT, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.INFRA_FAILED: frozenset({TrialState.PENDING, TrialState.DEAD}),
    TrialState.VERDICT: frozenset(),
    TrialState.DEAD: frozenset(),
}

ATTEMPT_TRANSITIONS: dict[AttemptState, frozenset[AttemptState]] = {
    AttemptState.PENDING: frozenset({AttemptState.RUNNING, AttemptState.INTERRUPTED}),
    AttemptState.RUNNING: frozenset(
        {AttemptState.SUCCEEDED, AttemptState.FAILED, AttemptState.INTERRUPTED}
    ),
    AttemptState.SUCCEEDED: frozenset(),
    AttemptState.FAILED: frozenset(),
    AttemptState.INTERRUPTED: frozenset(),
}

GROUP_TRANSITIONS: dict[GroupState, frozenset[GroupState]] = {
    GroupState.REQUESTED: frozenset({GroupState.RESERVED, GroupState.FAILED}),
    GroupState.RESERVED: frozenset({GroupState.CREATING, GroupState.FAILED}),
    GroupState.CREATING: frozenset({GroupState.PROVISIONING, GroupState.FAILED}),
    GroupState.PROVISIONING: frozenset({GroupState.READY, GroupState.FAILED}),
    GroupState.READY: frozenset({GroupState.RUNNING, GroupState.COLLECTING, GroupState.FAILED}),
    GroupState.RUNNING: frozenset({GroupState.COLLECTING, GroupState.FAILED}),
    GroupState.COLLECTING: frozenset({GroupState.DESTROYING, GroupState.FAILED}),
    GroupState.DESTROYING: frozenset({GroupState.DESTROYED, GroupState.FAILED}),
    GroupState.DESTROYED: frozenset(),
    GroupState.FAILED: frozenset({GroupState.DESTROYING, GroupState.DESTROYED}),
}

LEASE_TRANSITIONS: dict[LeaseStatus, frozenset[LeaseStatus]] = {
    LeaseStatus.ACTIVE: frozenset({LeaseStatus.RELEASED, LeaseStatus.EXPIRED, LeaseStatus.REVOKED}),
    LeaseStatus.RELEASED: frozenset(),
    LeaseStatus.EXPIRED: frozenset(),
    LeaseStatus.REVOKED: frozenset(),
}

ACTION_TRANSITIONS: dict[ActionStatus, frozenset[ActionStatus]] = {
    ActionStatus.PROPOSED: frozenset({ActionStatus.APPROVED, ActionStatus.REJECTED}),
    ActionStatus.APPROVED: frozenset({ActionStatus.EXECUTING, ActionStatus.REJECTED}),
    ActionStatus.EXECUTING: frozenset({ActionStatus.SUCCEEDED, ActionStatus.FAILED}),
    ActionStatus.SUCCEEDED: frozenset(),
    ActionStatus.FAILED: frozenset(),
    ActionStatus.REJECTED: frozenset(),
}

TERMINAL_TRIAL_STATES = frozenset({TrialState.VERDICT, TrialState.DEAD})
TERMINAL_RUN_STATES = frozenset({RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED})

EXCLUDABLE_FAILURES = frozenset(
    {
        FailureClass.TASK_FLAKY,
        FailureClass.VERIFIER_UNSTABLE,
        FailureClass.INFRA_ENV,
        FailureClass.INFRA_SANDBOX,
        FailureClass.INFRA_MODEL,
        FailureClass.HARNESS_CRASH,
        FailureClass.HARNESS_TREE_MUTATED,
        FailureClass.BUDGET_EXHAUSTED,
        FailureClass.SETUP_BUDGET,
        FailureClass.POLICY_BLOCKED,
        FailureClass.CHECKPOINT_FAILED,
        FailureClass.LEASE_LOST,
        FailureClass.NODE_LOST,
        FailureClass.UNSUPPORTED,
    }
)

FAILURE_COUNTS_AGAINST_MODEL = frozenset({FailureClass.MODEL_FAIL})


def ensure(transitions: dict, current, target, *, what: str = "state") -> None:
    try:
        allowed = transitions[current]
    except KeyError as exc:  # pragma: no cover - programmer error
        raise IllegalTransition(f"unknown {what}: {current!r}") from exc
    if target not in allowed:
        raise IllegalTransition(
            f"illegal {what} transition {getattr(current, 'value', current)} -> "
            f"{getattr(target, 'value', target)}"
        )


def ensure_run(current: RunStatus | str, target: RunStatus | str) -> None:
    ensure(RUN_TRANSITIONS, RunStatus(current), RunStatus(target), what="run")


def ensure_trial(current: TrialState | str, target: TrialState | str) -> None:
    ensure(TRIAL_TRANSITIONS, TrialState(current), TrialState(target), what="trial")


def ensure_attempt(current: AttemptState | str, target: AttemptState | str) -> None:
    ensure(ATTEMPT_TRANSITIONS, AttemptState(current), AttemptState(target), what="attempt")


def ensure_group(current: GroupState | str, target: GroupState | str) -> None:
    ensure(GROUP_TRANSITIONS, GroupState(current), GroupState(target), what="sandbox group")


def ensure_lease(current: LeaseStatus | str, target: LeaseStatus | str) -> None:
    ensure(LEASE_TRANSITIONS, LeaseStatus(current), LeaseStatus(target), what="lease")


def ensure_action(current: ActionStatus | str, target: ActionStatus | str) -> None:
    ensure(ACTION_TRANSITIONS, ActionStatus(current), ActionStatus(target), what="action")
