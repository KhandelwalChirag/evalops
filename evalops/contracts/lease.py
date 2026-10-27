"""Lease and Checkpoint: ownership and restart safety.

A lease makes exactly one worker responsible for a trial at a time. A
checkpoint makes requeue/resume cheap without pretending a stale environment is
still valid. Both are keyed to the environment digest and the harness manifest.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from evalops.contracts.base import (
    ContractError,
    as_enum,
    check_schema,
    content_id,
    is_hex64,
    new_id,
    normalize_digest,
    opt_int,
    opt_number,
    opt_str,
    reject_unknown,
    req_dict,
    req_int,
    req_str,
    require_prefix,
)
from evalops.contracts.enums import CheckpointKind, LeaseStatus, ResumeMode


class CheckpointRejected(ContractError):
    """The checkpoint belongs to a different environment or manifest."""


@dataclass
class Lease:
    trial_id: str
    run_id: str
    node_id: str
    group_id: str
    holder_id: str
    lease_id: str = field(default_factory=lambda: new_id("lease"))
    fence: int = 1
    attempt: int = 1
    acquired_at: float = field(default_factory=time.time)
    heartbeat_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    status: LeaseStatus = LeaseStatus.ACTIVE
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"lease: unsupported schema_version {self.schema_version}")
        require_prefix(self.trial_id, "trial", "lease.trial_id")
        require_prefix(self.run_id, "run", "lease.run_id")
        require_prefix(self.node_id, "node", "lease.node_id")
        require_prefix(self.group_id, "grp", "lease.group_id")
        if not self.holder_id:
            raise ContractError("lease.holder_id: must not be empty")
        if self.fence < 1 or self.attempt < 1:
            raise ContractError("lease: fence and attempt must be positive")
        if self.expires_at == 0.0:
            self.expires_at = self.heartbeat_at + 60.0

    @classmethod
    def acquire(
        cls,
        *,
        trial_id: str,
        run_id: str,
        node_id: str,
        group_id: str,
        holder_id: str,
        attempt: int = 1,
        fence: int = 1,
        ttl_s: int = 60,
        now: Optional[float] = None,
    ) -> "Lease":
        now = time.time() if now is None else now
        return cls(
            trial_id=trial_id,
            run_id=run_id,
            node_id=node_id,
            group_id=group_id,
            holder_id=holder_id,
            attempt=attempt,
            fence=fence,
            acquired_at=now,
            heartbeat_at=now,
            expires_at=now + ttl_s,
        )

    def is_expired(self, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        return self.status is LeaseStatus.ACTIVE and now >= self.expires_at

    def assert_holder(self, fence: int, *, now: Optional[float] = None) -> None:
        if self.status is not LeaseStatus.ACTIVE:
            raise ContractError(f"lease {self.lease_id!r} is {self.status.value}, not ACTIVE")
        if self.is_expired(now):
            raise ContractError(f"lease {self.lease_id!r} has expired")
        if fence != self.fence:
            raise ContractError(
                f"stale lease fence: holder has {fence}, lease is at {self.fence}"
            )

    def heartbeat(self, *, ttl_s: int = 60, now: Optional[float] = None) -> None:
        if self.status is not LeaseStatus.ACTIVE:
            raise ContractError(f"cannot heartbeat a {self.status.value} lease")
        now = time.time() if now is None else now
        self.heartbeat_at = now
        self.expires_at = now + ttl_s

    def release(self, *, now: Optional[float] = None) -> None:
        if self.status is not LeaseStatus.ACTIVE:
            return
        self.status = LeaseStatus.RELEASED
        self.heartbeat_at = time.time() if now is None else now

    def expire(self, *, now: Optional[float] = None) -> None:
        if self.status is not LeaseStatus.ACTIVE:
            return
        self.status = LeaseStatus.EXPIRED
        self.heartbeat_at = time.time() if now is None else now

    def revoke(self, *, now: Optional[float] = None) -> None:
        if self.status is not LeaseStatus.ACTIVE:
            return
        self.status = LeaseStatus.REVOKED
        self.heartbeat_at = time.time() if now is None else now

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "trial_id": self.trial_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "group_id": self.group_id,
            "holder_id": self.holder_id,
            "fence": self.fence,
            "attempt": self.attempt,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
            "status": self.status.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "lease") -> "Lease":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "lease_id",
                "trial_id",
                "run_id",
                "node_id",
                "group_id",
                "holder_id",
                "fence",
                "attempt",
                "acquired_at",
                "heartbeat_at",
                "expires_at",
                "status",
            },
            where,
        )
        return cls(
            lease_id=req_str(data, "lease_id", where),
            trial_id=req_str(data, "trial_id", where),
            run_id=req_str(data, "run_id", where),
            node_id=req_str(data, "node_id", where),
            group_id=req_str(data, "group_id", where),
            holder_id=req_str(data, "holder_id", where),
            fence=req_int(data, "fence", where),
            attempt=req_int(data, "attempt", where),
            acquired_at=opt_number(data, "acquired_at", time.time(), where),
            heartbeat_at=opt_number(data, "heartbeat_at", time.time(), where),
            expires_at=opt_number(data, "expires_at", 0.0, where),
            status=as_enum(LeaseStatus, data.get("status", LeaseStatus.ACTIVE.value), f"{where}.status"),
        )


@dataclass(frozen=True)
class WorkspaceCheckpoint:
    kind: str
    artifact_sha: str
    size: int = 0

    def __post_init__(self) -> None:
        if self.kind not in {"tar", "patch", "snapshot"}:
            raise ContractError("checkpoint.workspace.kind: expected tar, patch, or snapshot")
        if not is_hex64(self.artifact_sha):
            raise ContractError("checkpoint.workspace.artifact_sha: expected a sha256 hex digest")
        if self.size < 0:
            raise ContractError("checkpoint.workspace.size: must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "artifact_sha": self.artifact_sha, "size": self.size}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "workspace") -> "WorkspaceCheckpoint":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"kind", "artifact_sha", "size"}, where)
        return cls(
            kind=req_str(data, "kind", where),
            artifact_sha=req_str(data, "artifact_sha", where),
            size=opt_int(data, "size", 0, where),
        )


@dataclass(frozen=True)
class HarnessState:
    kind: str = "none"
    artifact_sha: str = ""

    def __post_init__(self) -> None:
        if self.kind not in {"none", "session", "file"}:
            raise ContractError("checkpoint.harness_state.kind: expected none, session, or file")
        if self.kind == "none":
            if self.artifact_sha:
                raise ContractError("checkpoint.harness_state.artifact_sha: must be empty for none")
        elif not is_hex64(self.artifact_sha):
            raise ContractError("checkpoint.harness_state.artifact_sha: expected a sha256 hex digest")

    def to_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "artifact_sha": self.artifact_sha}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "harness_state") -> "HarnessState":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"kind", "artifact_sha"}, where)
        return cls(
            kind=opt_str(data, "kind", "none", where),
            artifact_sha=opt_str(data, "artifact_sha", "", where),
        )


@dataclass(frozen=True)
class CheckpointState:
    phase: str
    step_index: Optional[int] = None
    transcript_offset: int = 0

    def __post_init__(self) -> None:
        if not self.phase:
            raise ContractError("checkpoint.state.phase: must not be empty")
        if self.step_index is not None and self.step_index < 0:
            raise ContractError("checkpoint.state.step_index: must be non-negative")
        if self.transcript_offset < 0:
            raise ContractError("checkpoint.state.transcript_offset: must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "step_index": self.step_index,
            "transcript_offset": self.transcript_offset,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "state") -> "CheckpointState":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"phase", "step_index", "transcript_offset"}, where)
        return cls(
            phase=req_str(data, "phase", where),
            step_index=(None if data.get("step_index") is None else int(data["step_index"])),
            transcript_offset=opt_int(data, "transcript_offset", 0, where),
        )


@dataclass(frozen=True)
class Checkpoint:
    trial_id: str
    attempt: int
    env_digest: str
    manifest_hash: str
    kind: CheckpointKind
    state: CheckpointState
    workspace: WorkspaceCheckpoint
    harness_state: HarnessState = field(default_factory=HarnessState)
    resume_mode: ResumeMode = ResumeMode.NONE
    checkpoint_id: str = ""
    created_at: float = field(default_factory=time.time)
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"checkpoint: unsupported schema_version {self.schema_version}")
        require_prefix(self.trial_id, "trial", "checkpoint.trial_id")
        if self.attempt < 1:
            raise ContractError("checkpoint.attempt: must be positive")
        object.__setattr__(self, "created_at", float(self.created_at))
        object.__setattr__(self, "env_digest", normalize_digest(self.env_digest))
        object.__setattr__(self, "manifest_hash", normalize_digest(self.manifest_hash))
        if self.kind is CheckpointKind.MID_TRIAL and self.resume_mode is ResumeMode.NONE:
            raise ContractError(
                "checkpoint: a MID_TRIAL checkpoint cannot declare resume_mode none"
            )
        expected = content_id("ckpt", self._identity_payload())
        if self.checkpoint_id and self.checkpoint_id != expected:
            raise ContractError(f"checkpoint.checkpoint_id: expected {expected!r}")
        if not self.checkpoint_id:
            object.__setattr__(self, "checkpoint_id", expected)

    def _identity_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trial_id": self.trial_id,
            "attempt": self.attempt,
            "env_digest": self.env_digest,
            "manifest_hash": self.manifest_hash,
            "kind": self.kind.value,
            "state": self.state.to_dict(),
            "workspace": self.workspace.to_dict(),
            "harness_state": self.harness_state.to_dict(),
            "resume_mode": self.resume_mode.value,
            "created_at": self.created_at,
        }

    @classmethod
    def create(
        cls,
        *,
        trial_id: str,
        attempt: int,
        env_digest: str,
        manifest_hash: str,
        kind: CheckpointKind,
        state: CheckpointState,
        workspace: WorkspaceCheckpoint,
        harness_state: Optional[HarnessState] = None,
        resume_mode: ResumeMode = ResumeMode.NONE,
        created_at: Optional[float] = None,
    ) -> "Checkpoint":
        return cls(
            trial_id=trial_id,
            attempt=attempt,
            env_digest=env_digest,
            manifest_hash=manifest_hash,
            kind=kind,
            state=state,
            workspace=workspace,
            harness_state=harness_state or HarnessState(),
            resume_mode=resume_mode,
            created_at=time.time() if created_at is None else created_at,
        )

    def compatibility_error(self, env_digest: str, manifest_hash: str) -> str:
        if normalize_digest(env_digest) != self.env_digest:
            return "environment digest changed; the checkpoint is from a different recipe"
        if normalize_digest(manifest_hash) != self.manifest_hash:
            return "harness manifest changed; the checkpoint is from a different harness"
        return ""

    def assert_compatible(self, env_digest: str, manifest_hash: str) -> None:
        reason = self.compatibility_error(env_digest, manifest_hash)
        if reason:
            raise CheckpointRejected(reason)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "checkpoint_id": self.checkpoint_id,
            "trial_id": self.trial_id,
            "attempt": self.attempt,
            "env_digest": self.env_digest,
            "manifest_hash": self.manifest_hash,
            "kind": self.kind.value,
            "state": self.state.to_dict(),
            "workspace": self.workspace.to_dict(),
            "harness_state": self.harness_state.to_dict(),
            "resume_mode": self.resume_mode.value,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "checkpoint") -> "Checkpoint":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "checkpoint_id",
                "trial_id",
                "attempt",
                "env_digest",
                "manifest_hash",
                "kind",
                "state",
                "workspace",
                "harness_state",
                "resume_mode",
                "created_at",
            },
            where,
        )
        return cls(
            checkpoint_id=opt_str(data, "checkpoint_id", "", where),
            trial_id=req_str(data, "trial_id", where),
            attempt=req_int(data, "attempt", where),
            env_digest=req_str(data, "env_digest", where),
            manifest_hash=req_str(data, "manifest_hash", where),
            kind=as_enum(CheckpointKind, req_str(data, "kind", where), f"{where}.kind"),
            state=CheckpointState.from_dict(req_dict(data, "state", where), f"{where}.state"),
            workspace=WorkspaceCheckpoint.from_dict(
                req_dict(data, "workspace", where), f"{where}.workspace"
            ),
            harness_state=HarnessState.from_dict(
                req_dict(data, "harness_state", where), f"{where}.harness_state"
            ),
            resume_mode=as_enum(
                ResumeMode, data.get("resume_mode", ResumeMode.NONE.value), f"{where}.resume_mode"
            ),
            created_at=opt_number(data, "created_at", time.time(), where),
        )
