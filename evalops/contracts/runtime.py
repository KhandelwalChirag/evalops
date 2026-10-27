"""SandboxGroup and NodeManager: the execution seam.

A trial gets one ephemeral SandboxGroup (one or more containers). A NodeManager
decides where it runs, enforces capacity, and guarantees cleanup. The existing
Docker provider is the first NodeDriver behind this seam.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Mapping, Optional, Protocol

from evalops.contracts.base import (
    ContractError,
    as_enum,
    new_id,
    opt_dict,
    opt_int,
    opt_list,
    opt_number,
    opt_str,
    reject_unknown,
    req_dict,
    req_int,
    req_number,
    req_str,
    require_prefix,
)
from evalops.contracts.enums import CapacityStatus, GroupState, NodeStatus
from evalops.contracts.harness import Resources
from evalops.exec.base import ExecResult, Sandbox

if TYPE_CHECKING:
    from evalops.contracts.lease import Checkpoint


NETWORK_MODES = frozenset({"none", "egress-allowlist", "full"})
NODE_KINDS = frozenset({"local", "ssh", "cloud"})


@dataclass(frozen=True)
class NodeCapacity:
    cpus: float
    memory_mb: int
    disk_mb: int
    max_containers: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "cpus", float(self.cpus))
        if self.cpus <= 0 or self.memory_mb <= 0 or self.disk_mb < 0 or self.max_containers < 1:
            raise ContractError("node capacity: values must be positive (disk may be zero)")

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "disk_mb": self.disk_mb,
            "max_containers": self.max_containers,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "capacity") -> "NodeCapacity":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"cpus", "memory_mb", "disk_mb", "max_containers"}, where)
        return cls(
            cpus=req_number(data, "cpus", where),
            memory_mb=req_int(data, "memory_mb", where),
            disk_mb=req_int(data, "disk_mb", where),
            max_containers=req_int(data, "max_containers", where),
        )


@dataclass(frozen=True)
class Node:
    node_id: str
    kind: str
    endpoint: str
    capacity: NodeCapacity
    allocatable: NodeCapacity
    labels: dict[str, str] = field(default_factory=dict)
    status: NodeStatus = NodeStatus.READY
    last_heartbeat: float = 0.0
    agent_version: str = "1"

    def __post_init__(self) -> None:
        require_prefix(self.node_id, "node", "node.node_id")
        if self.kind not in NODE_KINDS:
            raise ContractError(f"node.kind: expected one of {sorted(NODE_KINDS)}")
        if not self.endpoint:
            raise ContractError("node.endpoint: must not be empty")
        if self.allocatable.cpus > self.capacity.cpus:
            raise ContractError("node.allocatable.cpus: cannot exceed capacity")
        if self.allocatable.memory_mb > self.capacity.memory_mb:
            raise ContractError("node.allocatable.memory_mb: cannot exceed capacity")
        if self.allocatable.disk_mb > self.capacity.disk_mb:
            raise ContractError("node.allocatable.disk_mb: cannot exceed capacity")
        if self.allocatable.max_containers > self.capacity.max_containers:
            raise ContractError("node.allocatable.max_containers: cannot exceed capacity")

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "endpoint": self.endpoint,
            "capacity": self.capacity.to_dict(),
            "allocatable": self.allocatable.to_dict(),
            "labels": dict(self.labels),
            "status": self.status.value,
            "last_heartbeat": self.last_heartbeat,
            "agent_version": self.agent_version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "node") -> "Node":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data,
            {
                "node_id",
                "kind",
                "endpoint",
                "capacity",
                "allocatable",
                "labels",
                "status",
                "last_heartbeat",
                "agent_version",
            },
            where,
        )
        labels = opt_dict(data, "labels", where)
        return cls(
            node_id=req_str(data, "node_id", where),
            kind=req_str(data, "kind", where),
            endpoint=req_str(data, "endpoint", where),
            capacity=NodeCapacity.from_dict(req_dict(data, "capacity", where), f"{where}.capacity"),
            allocatable=NodeCapacity.from_dict(
                req_dict(data, "allocatable", where), f"{where}.allocatable"
            ),
            labels={str(k): str(v) for k, v in labels.items()},
            status=as_enum(NodeStatus, data.get("status", NodeStatus.READY.value), f"{where}.status"),
            last_heartbeat=opt_number(data, "last_heartbeat", 0.0, where),
            agent_version=opt_str(data, "agent_version", "1", where),
        )


@dataclass(frozen=True)
class PlacementRequest:
    trial_id: str
    recipe_id: str
    resources: Resources
    labels: dict[str, str] = field(default_factory=dict)
    network_mode: str = "none"
    timeout_s: int = 900

    def __post_init__(self) -> None:
        require_prefix(self.trial_id, "trial", "placement_request.trial_id")
        require_prefix(self.recipe_id, "rec", "placement_request.recipe_id")
        if self.network_mode not in NETWORK_MODES:
            raise ContractError(
                f"placement_request.network_mode: expected one of {sorted(NETWORK_MODES)}"
            )
        if self.timeout_s <= 0:
            raise ContractError("placement_request.timeout_s: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "trial_id": self.trial_id,
            "recipe_id": self.recipe_id,
            "resources": self.resources.to_dict(),
            "labels": dict(self.labels),
            "network_mode": self.network_mode,
            "timeout_s": self.timeout_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "placement_request") -> "PlacementRequest":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data, {"trial_id", "recipe_id", "resources", "labels", "network_mode", "timeout_s"}, where
        )
        labels = opt_dict(data, "labels", where)
        return cls(
            trial_id=req_str(data, "trial_id", where),
            recipe_id=req_str(data, "recipe_id", where),
            resources=Resources.from_dict(
                req_dict(data, "resources", where), f"{where}.resources"
            ),
            labels={str(k): str(v) for k, v in labels.items()},
            network_mode=opt_str(data, "network_mode", "none", where),
            timeout_s=opt_int(data, "timeout_s", 900, where),
        )


@dataclass(frozen=True)
class Placement:
    placement_id: str
    node_id: str
    group_id: str
    reserved: Resources

    def __post_init__(self) -> None:
        require_prefix(self.placement_id, "plc", "placement.placement_id")
        require_prefix(self.node_id, "node", "placement.node_id")
        require_prefix(self.group_id, "grp", "placement.group_id")

    def to_dict(self) -> dict[str, Any]:
        return {
            "placement_id": self.placement_id,
            "node_id": self.node_id,
            "group_id": self.group_id,
            "reserved": self.reserved.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "placement") -> "Placement":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"placement_id", "node_id", "group_id", "reserved"}, where)
        return cls(
            placement_id=req_str(data, "placement_id", where),
            node_id=req_str(data, "node_id", where),
            group_id=req_str(data, "group_id", where),
            reserved=Resources.from_dict(
                req_dict(data, "reserved", where), f"{where}.reserved"
            ),
        )


@dataclass(frozen=True)
class CapacityDecision:
    status: CapacityStatus
    reason: str
    retry_after_s: int = 0
    blocking_nodes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.reason:
            raise ContractError("capacity_decision.reason: must not be empty")
        if self.retry_after_s < 0:
            raise ContractError("capacity_decision.retry_after_s: must be non-negative")

    @classmethod
    def temporary(
        cls, reason: str, *, retry_after_s: int = 30, blocking_nodes: Optional[list[str]] = None
    ) -> "CapacityDecision":
        return cls(
            status=CapacityStatus.TEMPORARY,
            reason=reason,
            retry_after_s=retry_after_s,
            blocking_nodes=list(blocking_nodes or []),
        )

    @classmethod
    def impossible(cls, reason: str) -> "CapacityDecision":
        return cls(status=CapacityStatus.IMPOSSIBLE, reason=reason)

    @property
    def retryable(self) -> bool:
        return self.status is CapacityStatus.TEMPORARY

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "retry_after_s": self.retry_after_s,
            "blocking_nodes": list(self.blocking_nodes),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "capacity_decision") -> "CapacityDecision":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"status", "reason", "retry_after_s", "blocking_nodes"}, where)
        return cls(
            status=as_enum(CapacityStatus, req_str(data, "status", where), f"{where}.status"),
            reason=req_str(data, "reason", where),
            retry_after_s=opt_int(data, "retry_after_s", 0, where),
            blocking_nodes=[str(x) for x in opt_list(data, "blocking_nodes", where)],
        )


@dataclass(frozen=True)
class GroupStats:
    cpu_pct: float = 0.0
    mem_bytes: int = 0
    pids: int = 0
    net_rx_bytes: int = 0
    net_tx_bytes: int = 0
    disk_bytes: int = 0
    oom_killed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "cpu_pct", float(self.cpu_pct))

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpu_pct": self.cpu_pct,
            "mem_bytes": self.mem_bytes,
            "pids": self.pids,
            "net_rx_bytes": self.net_rx_bytes,
            "net_tx_bytes": self.net_tx_bytes,
            "disk_bytes": self.disk_bytes,
            "oom_killed": self.oom_killed,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "group_stats") -> "GroupStats":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data,
            {"cpu_pct", "mem_bytes", "pids", "net_rx_bytes", "net_tx_bytes", "disk_bytes", "oom_killed"},
            where,
        )
        from evalops.contracts.base import opt_bool

        return cls(
            cpu_pct=opt_number(data, "cpu_pct", 0.0, where),
            mem_bytes=opt_int(data, "mem_bytes", 0, where),
            pids=opt_int(data, "pids", 0, where),
            net_rx_bytes=opt_int(data, "net_rx_bytes", 0, where),
            net_tx_bytes=opt_int(data, "net_tx_bytes", 0, where),
            disk_bytes=opt_int(data, "disk_bytes", 0, where),
            oom_killed=opt_bool(data, "oom_killed", False, where),
        )


class SandboxGroup(Protocol):
    """One trial's ephemeral environment. Never pooled, never reused."""

    group_id: str
    trial_id: str
    recipe_id: str
    node_id: str
    state: GroupState
    primary: Sandbox
    services: Mapping[str, Sandbox]

    def exec(
        self,
        cmd: str,
        *,
        service: str = "primary",
        timeout: int = 300,
        cwd: Optional[str] = None,
    ) -> ExecResult: ...

    def put_text(self, path: str, content: str, *, service: str = "primary") -> None: ...

    def get_text(self, path: str, *, service: str = "primary") -> str: ...

    def exists(self, path: str, *, service: str = "primary") -> bool: ...

    def tree_hash(self, path: Optional[str] = None, *, service: str = "primary") -> str: ...

    def diff(self, *, service: str = "primary") -> str: ...

    def apply_patch(self, patch: str, *, service: str = "primary") -> None: ...

    def copy_out(self, path: str, host_dir: str, *, service: str = "primary") -> list[str]: ...

    def copy_in(self, path: str, host_path: str, *, service: str = "primary") -> None: ...

    def stats(self) -> GroupStats: ...

    def logs(self, *, service: str = "primary", tail: int = 200) -> str: ...

    def checkpoint(self) -> "Checkpoint": ...

    def destroy(self) -> None: ...


class NodeManager(Protocol):
    """Placement, reservation, lifecycle, and garbage collection for nodes."""

    def register(self, node: Node) -> None: ...

    def deregister(self, node_id: str) -> None: ...

    def nodes(self, labels: Optional[Mapping[str, str]] = None) -> list[Node]: ...

    def reserve(self, req: PlacementRequest) -> "Placement | CapacityDecision": ...

    def release(self, placement: Placement) -> None: ...

    def create_group(self, placement: Placement, recipe: Any) -> SandboxGroup: ...

    def groups(self, run_id: Optional[str] = None) -> list[SandboxGroup]: ...

    def gc(self) -> Any: ...

    def drain(self, node_id: str) -> None: ...


def new_node_id() -> str:
    return new_id("node")


def new_group_id() -> str:
    return new_id("grp")


def new_placement_id() -> str:
    return new_id("plc")
