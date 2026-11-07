"""Execution plane: local process and Docker sandbox groups."""

from benchy.execution.base import (
    ExecResult,
    GroupStats,
    LocalGroup,
    SandboxDestroyed,
    SandboxError,
    SandboxOOM,
    SandboxTimeout,
    apply_fsdiff,
    build_fsdiff,
    safe_relative,
    seed_file,
    snapshot_tree,
)
from benchy.execution.factory import DockerGroup, GroupManager, docker_available

__all__ = [
    "DockerGroup",
    "ExecResult",
    "GroupManager",
    "GroupStats",
    "LocalGroup",
    "SandboxDestroyed",
    "SandboxError",
    "SandboxOOM",
    "SandboxTimeout",
    "apply_fsdiff",
    "build_fsdiff",
    "docker_available",
    "safe_relative",
    "seed_file",
    "snapshot_tree",
]
