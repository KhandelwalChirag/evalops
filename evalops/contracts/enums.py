"""Enums shared by more than one contract."""

from __future__ import annotations

from enum import Enum


class ManifestStatus(str, Enum):
    DRAFT = "draft"
    PROPOSED = "proposed"
    GATED = "gated"
    FROZEN = "frozen"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class ResumeMode(str, Enum):
    NONE = "none"
    CHECKPOINT_ONLY = "checkpoint_only"
    FULL = "full"


class GroupState(str, Enum):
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


class NodeStatus(str, Enum):
    READY = "ready"
    DRAINING = "draining"
    UNHEALTHY = "unhealthy"
    OFFLINE = "offline"


class CapacityStatus(str, Enum):
    TEMPORARY = "temporary"
    IMPOSSIBLE = "impossible"


class LeaseStatus(str, Enum):
    ACTIVE = "ACTIVE"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class CheckpointKind(str, Enum):
    TRIAL_BOUNDARY = "TRIAL_BOUNDARY"
    MID_TRIAL = "MID_TRIAL"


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
    PROPOSE_RECIPE_PATCH = "PROPOSE_RECIPE_PATCH"


class ActionStatus(str, Enum):
    PROPOSED = "PROPOSED"
    APPROVED = "APPROVED"
    EXECUTING = "EXECUTING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    REJECTED = "REJECTED"
