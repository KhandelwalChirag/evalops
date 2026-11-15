"""Node management: the scheduler owns placement, NodeManager owns capacity.

Implements the ``NodeManager`` contract from docs/benchy/07 §2.2 and the
remote node-agent contract from 14 §5 (heartbeat, create/destroy/exec).
Local mode needs no cloud: :class:`LocalNodeManager` derives capacity from
the host (``os.cpu_count()`` + ``/proc/meminfo``) and reserves atomically.
A remote SSH box is exposed through :class:`SSHNodeAgent`, which speaks the
same create/destroy/exec surface over the ``evalops`` SSH provider.

Placement rules (07 §4/§5) are non-negotiable:

- "No room right now" → ``temporary`` decision (queue and retry).
- "Task needs more than any node has" → ``impossible`` decision, with the
  numbers in the reason. Never run under-provisioned.
- ``drain`` stops new placements; ``preempt`` checkpoints first, then
  requeues every affected trial as ``NODE_LOST``.

All mutating operations emit ``node.*`` / ``action.*`` events with reasons
when a :class:`~benchy.store.Store` is attached, and record them in
``manager.events`` otherwise so the behaviour is observable without a DB.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping, Optional, Protocol

from benchy.recovery import record_exclusion, requeue_reason
from benchy.states import FailureClass

if TYPE_CHECKING:  # pragma: no cover
    from benchy.execution.factory import GroupManager
    from benchy.store import Store


class NodeStatus(str, Enum):
    READY = "ready"
    DRAINING = "draining"
    DOWN = "down"
    STARTING = "starting"

    def __str__(self) -> str:  # pragma: no cover - display only
        return self.value


# ---------------------------------------------------------------------------
# Capacity / nodes
# ---------------------------------------------------------------------------


@dataclass
class NodeCapacity:
    cpus: float = 1.0
    memory_mb: int = 512
    disk_mb: int = 0  # 0 = not tracked / not enforced
    max_containers: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "disk_mb": self.disk_mb,
            "max_containers": self.max_containers,
        }

    def fits(self, needs: "NodeCapacity") -> bool:
        if needs.cpus > self.cpus:
            return False
        if needs.memory_mb > self.memory_mb:
            return False
        if needs.disk_mb and self.disk_mb and needs.disk_mb > self.disk_mb:
            return False
        if needs.max_containers > self.max_containers:
            return False
        return True

    def free_minus(self, used: "NodeCapacity") -> "NodeCapacity":
        return NodeCapacity(
            cpus=max(0.0, self.cpus - used.cpus),
            memory_mb=max(0, self.memory_mb - used.memory_mb),
            disk_mb=max(0, self.disk_mb - used.disk_mb) if self.disk_mb else 0,
            max_containers=max(0, self.max_containers - used.max_containers),
        )

    def add(self, other: "NodeCapacity") -> "NodeCapacity":
        return NodeCapacity(
            cpus=self.cpus + other.cpus,
            memory_mb=self.memory_mb + other.memory_mb,
            disk_mb=self.disk_mb + other.disk_mb,
            max_containers=self.max_containers + other.max_containers,
        )

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | None) -> "NodeCapacity":
        data = dict(data or {})
        return cls(
            cpus=float(data.get("cpus") or 0.0),
            memory_mb=int(data.get("memory_mb") or 0),
            disk_mb=int(data.get("disk_mb") or 0),
            max_containers=int(data.get("max_containers") or 0),
        )


@dataclass
class Node:
    node_id: str
    kind: str = "local"  # local | ssh | modal | ...
    endpoint: str = ""
    labels: dict[str, str] = field(default_factory=dict)
    capacity: NodeCapacity = field(default_factory=NodeCapacity)
    allocatable: NodeCapacity | None = None
    status: NodeStatus = NodeStatus.READY
    last_heartbeat: float = field(default_factory=time.time)
    agent_version: str = "1"
    cost_per_hour_usd: float = 0.0

    def __post_init__(self) -> None:
        if isinstance(self.status, str):
            self.status = NodeStatus(self.status)
        if self.allocatable is None:
            self.allocatable = NodeCapacity(
                cpus=self.capacity.cpus,
                memory_mb=self.capacity.memory_mb,
                disk_mb=self.capacity.disk_mb,
                max_containers=self.capacity.max_containers,
            )

    def heartbeat(self, now: float | None = None) -> None:
        self.last_heartbeat = now if now is not None else time.time()
        if self.status is NodeStatus.DOWN:
            self.status = NodeStatus.READY

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "kind": self.kind,
            "endpoint": self.endpoint,
            "labels": dict(self.labels),
            "capacity": self.capacity.to_dict(),
            "allocatable": self.allocatable.to_dict() if self.allocatable else {},
            "status": self.status.value,
            "last_heartbeat": self.last_heartbeat,
            "agent_version": self.agent_version,
            "cost_per_hour_usd": self.cost_per_hour_usd,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Node":
        """Rebuild a node from the durable registry (see ``Store.save_node``)."""
        return cls(
            node_id=str(data.get("node_id", "")),
            kind=str(data.get("kind") or "local"),
            endpoint=str(data.get("endpoint") or ""),
            labels=dict(data.get("labels") or {}),
            capacity=NodeCapacity.from_dict(data.get("capacity")),
            allocatable=(
                NodeCapacity.from_dict(data.get("allocatable"))
                if data.get("allocatable")
                else None
            ),
            status=NodeStatus(str(data.get("status") or "ready")),
            last_heartbeat=float(data.get("last_heartbeat") or time.time()),
            agent_version=str(data.get("agent_version") or "1"),
            cost_per_hour_usd=float(data.get("cost_per_hour_usd") or 0.0),
        )


def local_node_capacity() -> NodeCapacity:
    """Capacity of this host, leaving headroom for the controller/worker."""
    cpus = float(os.cpu_count() or 2)
    memory_mb = 4096
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            if line.startswith("MemTotal:"):
                memory_mb = int(line.split()[1]) // 1024
                break
    except OSError:
        pass
    return NodeCapacity(
        cpus=max(1.0, cpus - 1.0),
        memory_mb=max(1024, int(memory_mb * 0.85)),
        disk_mb=0,
        max_containers=max(1, min(16, int(cpus))),
    )


def local_node(node_id: str = "node_local_1", **labels: str) -> Node:
    capacity = local_node_capacity()
    merged = {"arch": os.uname().machine if hasattr(os, "uname") else "unknown",
              "os": "linux", "runtime": "docker"}
    merged.update(labels)
    return Node(node_id=node_id, kind="local", labels=merged, capacity=capacity)


# ---------------------------------------------------------------------------
# Placement
# ---------------------------------------------------------------------------


@dataclass
class PlacementRequest:
    run_id: str
    trial_id: str
    recipe_id: str = ""
    needs: NodeCapacity = field(default_factory=lambda: NodeCapacity(cpus=1.0, memory_mb=512))
    required_labels: dict[str, str] = field(default_factory=dict)
    runtime: str = ""
    node_kind: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "recipe_id": self.recipe_id,
            "needs": self.needs.to_dict(),
            "required_labels": dict(self.required_labels),
            "runtime": self.runtime,
            "node_kind": self.node_kind,
        }


@dataclass
class Placement:
    placement_id: str
    node_id: str
    run_id: str
    trial_id: str
    resources: NodeCapacity
    reserved_at: float = field(default_factory=time.time)
    released_at: float | None = None
    status: str = "RESERVED"  # RESERVED | RELEASED

    def to_dict(self) -> dict[str, Any]:
        return {
            "placement_id": self.placement_id,
            "node_id": self.node_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "resources": self.resources.to_dict(),
            "reserved_at": self.reserved_at,
            "released_at": self.released_at,
            "status": self.status,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Placement":
        return cls(
            placement_id=str(data.get("placement_id", "")),
            node_id=str(data.get("node_id", "")),
            run_id=str(data.get("run_id", "")),
            trial_id=str(data.get("trial_id", "")),
            resources=NodeCapacity.from_dict(data.get("resources")),
            reserved_at=float(data.get("reserved_at") or time.time()),
            released_at=(
                float(data["released_at"])
                if data.get("released_at") is not None
                else None
            ),
            status=str(data.get("status") or "RESERVED"),
        )


@dataclass
class CapacityDecision:
    """A placement that cannot be served (07 §2.2)."""

    kind: str  # temporary | impossible
    reason: str
    retry_after_s: float = 0.0
    numbers: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def temporary(cls, reason: str, *, retry_after_s: float = 30.0,
                  numbers: dict[str, Any] | None = None) -> "CapacityDecision":
        return cls(kind="temporary", reason=reason, retry_after_s=float(retry_after_s),
                   numbers=dict(numbers or {}))

    @classmethod
    def impossible(cls, reason: str, numbers: dict[str, Any] | None = None) -> "CapacityDecision":
        return cls(kind="impossible", reason=reason, numbers=dict(numbers or {}))

    @property
    def is_temporary(self) -> bool:
        return self.kind == "temporary"

    @property
    def is_impossible(self) -> bool:
        return self.kind == "impossible"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "reason": self.reason,
            "retry_after_s": self.retry_after_s,
            "numbers": dict(self.numbers),
        }


@dataclass
class GcReport:
    removed_placements: int = 0
    removed_groups: int = 0
    reaped_nodes: int = 0
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "removed_placements": self.removed_placements,
            "removed_groups": self.removed_groups,
            "reaped_nodes": self.reaped_nodes,
            "detail": self.detail,
        }


@dataclass
class PreemptReport:
    node_id: str
    checkpointed: list[str] = field(default_factory=list)
    checkpoint_failures: list[str] = field(default_factory=list)
    checkpoint_unavailable: list[str] = field(default_factory=list)
    requeued: list[str] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)
    released_placements: int = 0
    reason: str = ""
    checkpoint_mode: str = "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "checkpointed": list(self.checkpointed),
            "checkpoint_failures": list(self.checkpoint_failures),
            "checkpoint_unavailable": list(self.checkpoint_unavailable),
            "requeued": list(self.requeued),
            "excluded": list(self.excluded),
            "released_placements": self.released_placements,
            "reason": self.reason,
            "checkpoint_mode": self.checkpoint_mode,
        }


# ---------------------------------------------------------------------------
# Node agent contract (remote node: heartbeat, create/destroy/exec)
# ---------------------------------------------------------------------------


class NodeAgent(Protocol):
    """A remote node agent exposes exactly these three operations (14 §5).

    The controller never reaches into a node any other way. Anything else a
    provider needs (file transfer, tree hash) rides on top of ``exec``.
    """

    node_id: str

    def heartbeat(self, *, timeout: int = 30) -> dict[str, Any]: ...
    def create(self, recipe: Any, purpose: str, *, run_id: str = "",
               trial_id: str = "") -> Any: ...
    def destroy(self, sandbox_id: str) -> None: ...
    def exec(self, sandbox_id: str, cmd: str, *, timeout: int = 300) -> Any: ...


class SSHNodeAgent:
    """Remote node agent over SSH, backed by the evalops SSH sandbox.

    This is a directory runner, not a hard isolation boundary (07 §8): the
    remote user can run anything as that user. The security profile is
    documented, not implied.
    """

    security_profile = {
        "isolation": "ssh directory per trial",
        "hard_boundary": False,
        "host_mounts": False,
        "docker_socket": False,
        "non_root": False,
        "network": "shares remote host",
    }

    def __init__(self, node_id: str = "node_ssh_1", *, host: str = "", user: str = ""):
        from evalops.exec.ssh import SSHProvider

        self.node_id = node_id
        self._provider = SSHProvider(host=host or None, user=user or None) \
            if (host or os.environ.get("EVALOPS_SSH_HOST")) else SSHProvider()
        self._sandboxes: dict[str, Any] = {}

    @property
    def provider(self) -> Any:
        return self._provider

    def heartbeat(self, *, timeout: int = 30) -> dict[str, Any]:
        error = self._provider.startup_check()
        return {"node_id": self.node_id, "ok": error is None,
                "error": error or "", "ts": time.time()}

    def create(self, recipe: Any, purpose: str, *, run_id: str = "",
               trial_id: str = "") -> Any:
        sandbox = self._provider.create(recipe, purpose, run_id=run_id, trial_id=trial_id)
        self._sandboxes[sandbox.sandbox_id] = sandbox
        return sandbox

    def destroy(self, sandbox_id: str) -> None:
        sandbox = self._sandboxes.pop(sandbox_id, None)
        if sandbox is not None:
            sandbox.destroy()

    def exec(self, sandbox_id: str, cmd: str, *, timeout: int = 300) -> Any:
        sandbox = self._sandboxes.get(sandbox_id)
        if sandbox is None:
            from evalops.exec.base import SandboxError

            raise SandboxError(f"unknown sandbox on node {self.node_id}: {sandbox_id}")
        return sandbox.exec(cmd, timeout=timeout)


# ---------------------------------------------------------------------------
# NodeManager
# ---------------------------------------------------------------------------


class NodeManager(Protocol):
    """07 §2.2 contract. The scheduler owns placement; the manager owns facts."""

    def register(self, node: Node) -> None: ...
    def deregister(self, node_id: str) -> None: ...
    def nodes(self, labels: Mapping[str, str] | None = None) -> list[Node]: ...
    def reserve(self, req: PlacementRequest) -> Placement | CapacityDecision: ...
    def release(self, placement: Placement) -> None: ...
    def create_group(self, placement: Placement, recipe: Any) -> Any: ...
    def groups(self, run_id: str | None = None) -> list[Any]: ...
    def gc(self) -> GcReport: ...
    def drain(self, node_id: str) -> None: ...


class LocalNodeManager:
    """Thread-safe in-memory NodeManager for local + SSH nodes.

    ``groups`` (a benchy :class:`GroupManager`) is optional: reservation and
    drain/preempt work without it; ``create_group`` needs it and fails loudly
    without one. ``store`` is optional: when attached, lifecycle events are
    persisted and preemption requeues trials in the DB.
    """

    def __init__(self, *, groups: "GroupManager | None" = None,
                 store: "Store | None" = None,
                 auto_register_local: bool = True,
                 checkpoint_fn: Callable[[str], bool] | None = None,
                 artifacts: Any | None = None):
        self.groups_manager = groups
        self.store = store
        self.checkpoint_fn = checkpoint_fn
        self.artifacts = artifacts
        self._lock = threading.RLock()
        self._nodes: dict[str, Node] = {}
        self._placements: dict[str, Placement] = {}
        self._groups: list[Any] = []
        self.events: list[dict[str, Any]] = []
        self._load_persisted()
        if auto_register_local and "node_local_1" not in self._nodes:
            # First run on this home: seed the durable registry. A previously
            # drained local node is loaded above and its status is preserved.
            self.register(local_node())

    def _artifact_store(self) -> Any | None:
        """Artifact store for exclusion evidence; built from the store's home."""
        if self.artifacts is None and self.store is not None:
            try:
                from benchy.artifacts import ArtifactStore

                self.artifacts = ArtifactStore(self.store.settings)
            except Exception:  # noqa: BLE001 - evidence is written when possible
                return None
        return self.artifacts

    # -- durable registry ----------------------------------------------------

    def _load_persisted(self) -> None:
        """Hydrate nodes/placements from the store so CLI calls share state."""
        if self.store is None:
            return
        try:
            for row in self.store.list_nodes():
                node = Node.from_dict(row)
                self._nodes[node.node_id] = node
            for row in self.store.list_placements():
                placement = Placement.from_dict(row)
                self._placements[placement.placement_id] = placement
        except Exception:  # noqa: BLE001 - old DBs/adapters must not block use
            return

    def _persist_node(self, node: Node) -> None:
        if self.store is None:
            return
        try:
            self.store.save_node(node.to_dict())
        except Exception:  # noqa: BLE001 - placement stays correct in memory
            pass

    def _persist_placement(self, placement: Placement) -> None:
        if self.store is None:
            return
        try:
            self.store.save_placement(placement.to_dict())
        except Exception:  # noqa: BLE001
            pass

    # -- events --------------------------------------------------------------

    def _emit(self, run_id: str, kind: str, data: dict[str, Any], *,
              trial_id: str | None = None, node_id: str | None = None) -> dict[str, Any]:
        event = {"run_id": run_id, "kind": kind, "data": dict(data),
                 "trial_id": trial_id, "node_id": node_id, "ts": time.time()}
        self.events.append(event)
        if self.store is not None:
            try:
                self.store.append_event(run_id, kind, data, trial_id=trial_id,
                                        node_id=node_id)
            except Exception:  # noqa: BLE001 - events must not break placement
                pass
        return event

    # -- registry ------------------------------------------------------------

    def register(self, node: Node) -> None:
        with self._lock:
            self._nodes[node.node_id] = node
            self._persist_node(node)
            self._emit("run_worker", "node.registered",
                       {"node_id": node.node_id, "kind": node.kind,
                        "capacity": node.capacity.to_dict(), "reason": "node registered"},
                       node_id=node.node_id)

    def deregister(self, node_id: str) -> None:
        with self._lock:
            node = self._nodes.pop(node_id, None)
            if node is None:
                return
            actives = [p for p in self._placements.values()
                       if p.node_id == node_id and p.status == "RESERVED"]
            for placement in actives:
                placement.status = "RELEASED"
                placement.released_at = time.time()
                self._persist_placement(placement)
            if self.store is not None:
                try:
                    self.store.delete_node(node_id)
                except Exception:  # noqa: BLE001
                    pass
            self._emit("run_worker", "node.deregistered",
                       {"node_id": node_id, "released_placements": len(actives),
                        "reason": "node deregistered; active placements released"},
                       node_id=node_id)

    def nodes(self, labels: Mapping[str, str] | None = None) -> list[Node]:
        with self._lock:
            result = list(self._nodes.values())
        if labels:
            result = [n for n in result if all(n.labels.get(k) == v for k, v in labels.items())]
        return result

    def heartbeat(self, node_id: str, *, now: float | None = None) -> Node | None:
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                return None
            node.heartbeat(now)
            self._persist_node(node)
            return node

    def sweep_stale(self, *, now: float | None = None, stale_after_s: float = 120.0) -> list[str]:
        ts = now if now is not None else time.time()
        reaped: list[str] = []
        with self._lock:
            for node in self._nodes.values():
                if node.status is NodeStatus.DOWN:
                    continue
                if ts - node.last_heartbeat > stale_after_s:
                    node.status = NodeStatus.DOWN
                    reaped.append(node.node_id)
                    self._persist_node(node)
                    self._emit("run_worker", "node.down",
                               {"node_id": node.node_id,
                                "reason": f"no heartbeat for {ts - node.last_heartbeat:.0f}s "
                                          f"(>{stale_after_s:.0f}s); node marked down"},
                               node_id=node.node_id)
        return reaped

    # -- capacity ------------------------------------------------------------

    def _used(self, node_id: str) -> NodeCapacity:
        used = NodeCapacity(cpus=0.0, memory_mb=0, disk_mb=0, max_containers=0)
        for placement in self._placements.values():
            if placement.node_id == node_id and placement.status == "RESERVED":
                used = used.add(placement.resources)
        return used

    def free_capacity(self, node_id: str) -> NodeCapacity:
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                return NodeCapacity(cpus=0.0, memory_mb=0, disk_mb=0, max_containers=0)
            allocatable = node.allocatable or node.capacity
            return allocatable.free_minus(self._used(node_id))

    def total_capacity(self, labels: Mapping[str, str] | None = None) -> NodeCapacity:
        total = NodeCapacity(cpus=0.0, memory_mb=0, disk_mb=0, max_containers=0)
        for node in self.nodes(labels):
            if node.status is NodeStatus.DOWN:
                continue
            allocatable = node.allocatable or node.capacity
            total = total.add(allocatable)
        return total

    def _eligible(self, req: PlacementRequest) -> list[Node]:
        result: list[Node] = []
        for node in self.nodes():
            if node.status in {NodeStatus.DRAINING, NodeStatus.DOWN}:
                continue
            if node.status is not NodeStatus.READY and node.status is not NodeStatus.STARTING:
                continue
            if req.node_kind and node.kind != req.node_kind:
                continue
            if req.runtime:
                if req.runtime not in {node.kind, node.labels.get("runtime", "")}:
                    continue
            if req.required_labels and not all(
                node.labels.get(k) == v for k, v in req.required_labels.items()
            ):
                continue
            result.append(node)
        return result

    def reserve(self, req: PlacementRequest) -> Placement | CapacityDecision:
        """Atomically hold capacity, or say exactly why placement cannot run."""
        with self._lock:
            eligible = self._eligible(req)
            if not eligible:
                reason = (
                    f"no node matches the request (labels={req.required_labels}, "
                    f"runtime={req.runtime or 'any'}, kind={req.node_kind or 'any'}); "
                    "retry when a matching node registers"
                )
                return CapacityDecision.temporary(
                    reason, retry_after_s=30.0,
                    numbers={"requested": req.needs.to_dict(), "eligible_nodes": 0},
                )
            total = NodeCapacity(cpus=0.0, memory_mb=0, disk_mb=0, max_containers=0)
            for node in eligible:
                allocatable = node.allocatable or node.capacity
                total = total.add(allocatable)
            if not total.fits(req.needs):
                reason = (
                    f"task floor requires {req.needs.cpus:g} CPU / {req.needs.memory_mb} MB "
                    f"(containers={req.needs.max_containers}); all eligible nodes together "
                    f"have {total.cpus:g} CPU / {total.memory_mb} MB "
                    f"(containers={total.max_containers}); this task can never fit and is "
                    "excluded with its requirement"
                )
                return CapacityDecision.impossible(
                    reason,
                    numbers={"requested": req.needs.to_dict(), "total": total.to_dict(),
                             "eligible_nodes": len(eligible)},
                )
            # Pick the eligible node with the most free cpus (then memory).
            best: Node | None = None
            best_free: NodeCapacity | None = None
            for node in eligible:
                free = (node.allocatable or node.capacity).free_minus(self._used(node.node_id))
                if not free.fits(req.needs):
                    continue
                if best is None or (free.cpus, free.memory_mb) > (best_free.cpus, best_free.memory_mb):  # type: ignore[union-attr]
                    best, best_free = node, free
            if best is None:
                free_any = NodeCapacity(cpus=0.0, memory_mb=0, disk_mb=0, max_containers=0)
                max_free_cpus = 0.0
                max_free_mem = 0
                for node in eligible:
                    free = (node.allocatable or node.capacity).free_minus(self._used(node.node_id))
                    free_any = free_any.add(free)
                    max_free_cpus = max(max_free_cpus, free.cpus)
                    max_free_mem = max(max_free_mem, free.memory_mb)
                reason = (
                    f"no room right now: request needs {req.needs.cpus:g} CPU / "
                    f"{req.needs.memory_mb} MB; the freest eligible node has "
                    f"{max_free_cpus:g} CPU / {max_free_mem} MB free; trial stays queued"
                )
                return CapacityDecision.temporary(
                    reason, retry_after_s=30.0,
                    numbers={"requested": req.needs.to_dict(), "free_total": free_any.to_dict(),
                             "max_free_cpus": max_free_cpus, "max_free_mem": max_free_mem},
                )
            placement = Placement(
                placement_id=f"plc_{uuid.uuid4().hex[:12]}",
                node_id=best.node_id,
                run_id=req.run_id,
                trial_id=req.trial_id,
                resources=NodeCapacity(
                    cpus=req.needs.cpus, memory_mb=req.needs.memory_mb,
                    disk_mb=req.needs.disk_mb, max_containers=req.needs.max_containers,
                ),
            )
            self._placements[placement.placement_id] = placement
            self._persist_placement(placement)
            self._emit(req.run_id, "node.reserved",
                       {"placement_id": placement.placement_id, "node_id": best.node_id,
                        "trial_id": req.trial_id, "reason": "capacity reserved atomically"},
                       trial_id=req.trial_id, node_id=best.node_id)
            return placement

    def release(self, placement: Placement) -> None:
        with self._lock:
            current = self._placements.get(placement.placement_id)
            if current is None:
                # Releasing an unknown placement is a no-op (idempotent).
                self._emit(placement.run_id, "node.released",
                           {"placement_id": placement.placement_id,
                            "reason": "release of unknown placement ignored"},
                           trial_id=placement.trial_id, node_id=placement.node_id)
                return
            if current.status == "RESERVED":
                current.status = "RELEASED"
                current.released_at = time.time()
                self._persist_placement(current)
            self._emit(current.run_id, "node.released",
                       {"placement_id": current.placement_id, "node_id": current.node_id,
                        "reason": "capacity released"},
                       trial_id=current.trial_id, node_id=current.node_id)

    # -- groups ---------------------------------------------------------------

    def create_group(self, placement: Placement, recipe: Any) -> Any:
        """Provision a fresh group for a reserved placement.

        ``recipe`` is a mapping with ``environment`` / ``resources`` /
        ``seed_files`` / ``purpose`` keys (benchy shape) or a full
        :class:`evalops.core.recipe.Recipe` translated into that shape.
        """
        if self.groups_manager is None:
            from evalops.exec.base import SandboxError

            raise SandboxError(
                "create_group requires a GroupManager; this NodeManager was "
                "constructed without one (reservation/drain/preempt still work)"
            )
        if hasattr(recipe, "to_dict"):
            environment = {"base_image": recipe.base_image, "workdir": recipe.workdir}
            resources = dict(getattr(recipe, "resources", {}) or {})
            seed_files = dict(getattr(recipe, "seed_files", {}) or {})
            purpose = "agent"
        else:
            mapping = dict(recipe or {})
            environment = dict(mapping.get("environment") or {})
            resources = dict(mapping.get("resources") or {})
            seed_files = dict(mapping.get("seed_files") or {})
            purpose = str(mapping.get("purpose") or "agent")
        with self._lock:
            group = self.groups_manager.create(
                run_id=placement.run_id,
                trial_id=placement.trial_id,
                purpose=purpose,
                recipe_id=placement.trial_id[:8],
                environment=environment,
                resources=resources,
                seed_files=seed_files,
                node_id=placement.node_id,
            )
            self._groups.append(group)
            self._emit(placement.run_id, "node.group_created",
                       {"group_id": group.group_id, "node_id": placement.node_id,
                        "reason": "fresh sandbox group provisioned for the placement"},
                       trial_id=placement.trial_id, node_id=placement.node_id)
            return group

    def groups(self, run_id: str | None = None) -> list[Any]:
        with self._lock:
            if run_id is None:
                return list(self._groups)
            return [g for g in self._groups if getattr(g, "run_id", "") == run_id]

    def gc(self) -> GcReport:
        report = GcReport()
        with self._lock:
            for placement in list(self._placements.values()):
                if placement.status != "RELEASED":
                    continue
                # Released placements are retained for audit; gc only counts.
                report.removed_placements += 0
            # Sandbox-group GC is the GroupManager's job (lease-scoped).
            if self.groups_manager is not None:
                try:
                    result = self.groups_manager.gc()
                    report.removed_groups = int(result.get("removed", 0))
                except Exception:  # noqa: BLE001 - gc is best-effort, never fatal
                    pass
            self._emit("run_worker", "node.gc",
                       {"reason": "garbage collection pass complete",
                        "removed_groups": report.removed_groups})
        return report

    # -- drain / preempt --------------------------------------------------------

    def drain(self, node_id: str) -> None:
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None:
                return
            node.status = NodeStatus.DRAINING
            self._persist_node(node)
            self._emit("run_worker", "node.drained",
                       {"node_id": node_id, "reason": "node draining: no new placements; "
                                                        "running trials finish or checkpoint"},
                       node_id=node_id)

    def preempt(
        self,
        node_id: str,
        *,
        store: "Store | None" = None,
        checkpoint_fn: Callable[[str], bool] | None = None,
        reason: str = "node preemption requested",
        checkpoint_timeout_s: float = 10.0,
    ) -> PreemptReport:
        """Checkpoint every affected trial first, then requeue as NODE_LOST.

        Ordering is the guarantee: checkpoint → release → requeue. Three
        checkpoint modes exist, and the report says which one ran:

        - ``in_process``: a ``checkpoint_fn`` (worker-owned executor) captures
          the live workspace;
        - ``cooperative``: no in-process hook (the CLI is a separate process),
          so a durable request in the store asks the worker that owns the lease
          to capture the checkpoint; the CLI waits up to
          ``checkpoint_timeout_s`` for a ``DONE``/``FAILED``/``UNAVAILABLE``
          outcome;
        - ``none``: no store and no hook — no checkpoint is possible.

        A trial whose checkpoint is unavailable is still requeued (it restarts
        clean), and the exact reason is recorded in the returned report, in a
        ``node.preempt_checkpoint`` event, and in the trial's requeue/exclusion
        reason. Nothing is silently dropped or silently "checkpointed".
        """
        store = store or self.store
        checkpoint_fn = checkpoint_fn or self.checkpoint_fn
        report = PreemptReport(node_id=node_id, reason=reason)
        if checkpoint_fn is not None:
            report.checkpoint_mode = "in_process"
        elif store is not None:
            report.checkpoint_mode = "cooperative"
        affected: list[str] = []
        with self._lock:
            for placement in self._placements.values():
                if placement.node_id == node_id and placement.status == "RESERVED":
                    affected.append(placement.trial_id)
            # Store-backed leases on this node are the durable truth: a CLI
            # invocation has no in-memory placements from the worker process.
            if store is not None:
                leases: list[Any] = []
                try:
                    leases = store.list_active_leases(node_id)
                except Exception:  # noqa: BLE001 - older adapter/store
                    leases = []
                if not leases:
                    for run in store.list_runs(limit=200):
                        for trial in store.list_trials(run.run_id):
                            try:
                                lease = store.active_lease(trial.trial_id)
                            except Exception:  # noqa: BLE001
                                continue
                            if lease is not None and lease.node_id == node_id:
                                leases.append(lease)
                for lease in leases:
                    if lease.trial_id not in affected:
                        affected.append(lease.trial_id)
            # 1) Checkpoint before preemption.
            checkpoint_ids: dict[str, str] = {}
            if checkpoint_fn is not None:
                for trial_id in affected:
                    if store is not None:
                        try:
                            if store.get_trial(trial_id).state.value in {"VERDICT", "DEAD"}:
                                continue
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        ok = checkpoint_fn(trial_id)
                    except Exception as exc:  # noqa: BLE001 - disclose, requeue clean
                        report.checkpoint_failures.append(
                            f"{trial_id}: {type(exc).__name__}: {exc}"
                        )
                        self._emit(_run_of(store, trial_id), "node.checkpoint_failed",
                                   {"node_id": node_id, "trial_id": trial_id,
                                    "reason": f"checkpoint before preempt failed: {exc}; "
                                              "trial restarts clean",
                                    "failure_class": "NODE_LOST"},
                                   trial_id=trial_id, node_id=node_id)
                    else:
                        if ok:
                            report.checkpointed.append(trial_id)
                        else:
                            report.checkpoint_failures.append(
                                f"{trial_id}: checkpoint hook returned no checkpoint"
                            )
            elif store is not None and affected:
                report = self._cooperative_checkpoints(
                    store, node_id, affected, report,
                    reason=reason, timeout_s=checkpoint_timeout_s,
                )
            for trial_id in report.checkpointed:
                try:
                    latest = store.latest_checkpoint(trial_id) if store else None
                    if latest is not None and latest.kind in {"MID_TRIAL", "PREEMPT"}:
                        checkpoint_ids[trial_id] = latest.checkpoint_id
                except Exception:  # noqa: BLE001
                    pass
            # 2) Release placements.
            for placement in self._placements.values():
                if placement.node_id == node_id and placement.status == "RESERVED":
                    placement.status = "RELEASED"
                    placement.released_at = time.time()
                    self._persist_placement(placement)
                    report.released_placements += 1
            # 3) Requeue durable trials with NODE_LOST.
            if store is not None:
                for trial_id in affected:
                    try:
                        trial = store.get_trial(trial_id)
                    except Exception:  # noqa: BLE001
                        continue
                    if trial.state.value in {"VERDICT", "DEAD"}:
                        continue
                    lease = store.active_lease(trial_id)
                    if lease is not None:
                        try:
                            store.release_lease(lease.lease_id, fence=lease.fence)
                        except Exception:  # noqa: BLE001
                            pass
                    run = store.get_run(trial.run_id)
                    max_infra = int(run.spec.retries.max_infra)
                    checkpointed = trial_id in report.checkpointed
                    outcome = _requeue_as_node_lost(
                        store,
                        trial_id,
                        reason=reason,
                        node_id=node_id,
                        checkpointed=checkpointed,
                        checkpoint_id=checkpoint_ids.get(trial_id, ""),
                        max_infra=max_infra,
                    )
                    if outcome["retryable"]:
                        report.requeued.append(trial_id)
                    else:
                        report.excluded.append(trial_id)
                        artifacts = self._artifact_store()
                        if artifacts is not None:
                            try:
                                record_exclusion(
                                    store,
                                    artifacts,
                                    trial_id=trial_id,
                                    reason=outcome["exclude_reason"],
                                    failure_class=FailureClass.NODE_LOST,
                                    run_id=trial.run_id,
                                    source="node_preempt",
                                    extra={
                                        "attempts": outcome["attempts"],
                                        "node_id": node_id,
                                        "checkpointed": checkpointed,
                                    },
                                )
                            except Exception as exc:  # noqa: BLE001 - disclose only
                                self._emit(
                                    trial.run_id, "node.exclusion_evidence_failed",
                                    {"trial_id": trial_id, "node_id": node_id,
                                     "reason": f"{type(exc).__name__}: {exc}"[:500]},
                                    trial_id=trial_id, node_id=node_id,
                                )
                        else:
                            self._emit(
                                trial.run_id, "node.exclusion_evidence_failed",
                                {"trial_id": trial_id, "node_id": node_id,
                                 "reason": "artifact store unavailable; exclusion "
                                           "reason and event are recorded, evidence "
                                           "blob is not"},
                                trial_id=trial_id, node_id=node_id,
                            )
                    if outcome["retryable"]:
                        store.append_event(
                            trial.run_id,
                            "trial.requeued",
                            {"reason": outcome["exclude_reason"],
                             "failure_class": "NODE_LOST",
                             "retryable": True,
                             "checkpointed": checkpointed,
                             "checkpoint_id": checkpoint_ids.get(trial_id, "")},
                            trial_id=trial_id, node_id=node_id,
                        )
                    # An excluded trial already got one trial.excluded event with
                    # its evidence from record_exclusion; do not duplicate it.
                    store.append_event(
                        trial.run_id, "action.preempt",
                        {"type": "REQUEUE" if outcome["retryable"] else "EXCLUDE",
                         "node_id": node_id,
                         "reason": f"preempted with {reason}; "
                                   f"checkpoint {'captured' if checkpointed else 'not captured'}",
                         "failure_class": "NODE_LOST"},
                        trial_id=trial_id, node_id=node_id,
                    )
            # node.preempted is emitted to every affected run (the projection
            # lives on the run) plus the worker rollup, always with a reason.
            _data = {"node_id": node_id, "reason": reason,
                     "checkpointed": list(report.checkpointed),
                     "checkpoint_failures": list(report.checkpoint_failures),
                     "checkpoint_unavailable": list(report.checkpoint_unavailable),
                     "checkpoint_mode": report.checkpoint_mode,
                     "requeued": list(report.requeued),
                     "excluded": list(report.excluded),
                     "released_placements": report.released_placements,
                     "failure_class": "NODE_LOST"}
            _runs = set()
            if store is not None:
                for _trial_id in report.requeued + report.excluded:
                    try:
                        _runs.add(store.get_trial(_trial_id).run_id)
                    except Exception:  # noqa: BLE001
                        pass
            for _run_id in sorted(_runs):
                self._emit(_run_id, "node.preempted", _data, node_id=node_id)
            self._emit("run_worker", "node.preempted", _data, node_id=node_id)
            node = self._nodes.get(node_id)
            if node is not None and node.status is NodeStatus.DRAINING:
                node.status = NodeStatus.DOWN
                self._persist_node(node)
        return report

    def _cooperative_checkpoints(
        self,
        store: "Store",
        node_id: str,
        affected: list[str],
        report: PreemptReport,
        *,
        reason: str,
        timeout_s: float,
    ) -> PreemptReport:
        """Ask the worker that owns each live lease to checkpoint the trial.

        This is the fix for issue #24: the CLI cannot reach a live sandbox in
        another process, so the request is durable and the worker performs the
        capture on its next tick. The wait is bounded; every unserved or
        unavailable request becomes an explicit, user-visible failure instead
        of an empty success.
        """
        requests: dict[str, dict[str, Any]] = {}
        deadline = time.time() + max(0.0, float(timeout_s))
        for trial_id in affected:
            try:
                trial = store.get_trial(trial_id)
            except Exception:  # noqa: BLE001
                report.checkpoint_unavailable.append(
                    f"{trial_id}: trial is not readable from the store"
                )
                continue
            if trial.state.value in {"VERDICT", "DEAD"}:
                continue
            try:
                requests[trial_id] = store.create_preempt_request(
                    node_id=node_id,
                    trial_id=trial_id,
                    run_id=trial.run_id,
                    reason=reason,
                    requested_by="cli_preempt",
                    timeout_s=max(0.1, deadline - time.time()),
                )
            except Exception as exc:  # noqa: BLE001
                report.checkpoint_unavailable.append(
                    f"{trial_id}: could not record a checkpoint request "
                    f"({type(exc).__name__}: {exc})"
                )
        for trial_id, request in requests.items():
            remainder = max(0.0, deadline - time.time())
            try:
                done = store.wait_preempt_request(
                    request["request_id"], timeout_s=remainder
                ) or {}
            except Exception as exc:  # noqa: BLE001
                done = {"state": "EXPIRED", "detail": f"{type(exc).__name__}: {exc}"}
            state = str(done.get("state") or "EXPIRED")
            detail = str(done.get("detail") or "")
            checkpoint_id = str(done.get("checkpoint_id") or "")
            if state == "DONE" and checkpoint_id:
                # Confirm the checkpoint really exists and belongs to this trial.
                latest = None
                try:
                    latest = store.latest_checkpoint(trial_id)
                except Exception:  # noqa: BLE001
                    latest = None
                if latest is not None and latest.checkpoint_id == checkpoint_id:
                    report.checkpointed.append(trial_id)
                    continue
                state = "FAILED"
                detail = "worker reported a checkpoint id the store does not hold"
            if state in {"FAILED", "UNAVAILABLE"}:
                report.checkpoint_failures.append(
                    f"{trial_id}: {detail or state.lower()}"
                )
                # The worker already recorded this outcome for the request; the
                # CLI only needs to add its own event when nobody answered.
            else:
                if state != "EXPIRED":
                    try:
                        store.finish_preempt_request(
                            request["request_id"],
                            state="EXPIRED",
                            detail=(
                                "preempt deadline passed before the worker "
                                "reported a checkpoint outcome"
                            ),
                        )
                    except Exception:  # noqa: BLE001
                        pass
                report.checkpoint_unavailable.append(
                    f"{trial_id}: no live worker captured a checkpoint within "
                    f"{timeout_s:g}s; the trial restarts from a clean environment"
                )
                self._emit(
                    _run_of(store, trial_id),
                    "node.preempt_checkpoint",
                    {
                        "request_id": request["request_id"],
                        "node_id": node_id,
                        "trial_id": trial_id,
                        "outcome": "unavailable",
                        "reason": detail
                        or "no worker outcome before the preempt checkpoint deadline",
                    },
                    trial_id=trial_id,
                    node_id=node_id,
                )
        return report


def _run_of(store: Any, trial_id: str) -> str:
    if store is None:
        return "run_worker"
    try:
        return store.get_trial(trial_id).run_id
    except Exception:  # noqa: BLE001
        return "run_worker"


def _requeue_as_node_lost(
    store: Any,
    trial_id: str,
    *,
    reason: str,
    node_id: str,
    checkpointed: bool,
    checkpoint_id: str = "",
    max_infra: int = 2,
) -> dict[str, Any]:
    """Return a trial to PENDING with NODE_LOST (mirrors lease expiry).

    Active trial states cannot transition straight to PENDING through the
    validated state machine from every state, so this performs the same
    fenced write the lease-expiry path performs, with the NODE_LOST class.

    The reason states exactly whether a checkpoint was captured. Mid-trial
    resume is not implemented, so even a captured checkpoint leads to a clean
    restart; the difference is evidence and auditability, not resumption.
    """
    trial = store.get_trial(trial_id)
    attempts = int(trial.attempts or 0)
    retryable = attempts <= max(0, int(max_infra))
    new_state = "PENDING" if retryable else "DEAD"
    exclude_reason = requeue_reason(
        cause=FailureClass.NODE_LOST,
        detail=reason,
        node_id=node_id,
        attempt=attempts,
        checkpointed=checkpointed,
        checkpoint_id=checkpoint_id,
    )
    if not retryable:
        exclude_reason += (
            f"; retry budget exhausted ({attempts} attempt(s) > "
            f"max_infra={max(0, int(max_infra))})"
        )
    # Bypass ensure_trial deliberately: this is the infra-requeue path, and the
    # failure class + reason are the evidence. Record it the same way expire
    # does so fencing stays consistent (lease_fence reset).
    with store._tx() as c:  # noqa: SLF001 - same-store helper, shared tx domain
        c.execute(
            "UPDATE trials SET state=?, failure_class='NODE_LOST', excluded=?, "
            "exclude_reason=?, verdict=NULL, lease_fence=0, updated_at=? WHERE trial_id=?",
            (
                new_state,
                0 if retryable else 1,
                exclude_reason,
                time.time(),
                trial_id,
            ),
        )
        c.execute(
            "UPDATE attempts SET state='INTERRUPTED', failure_class='NODE_LOST', "
            "reason=?, finished_at=? WHERE trial_id=? AND state='RUNNING'",
            (reason, time.time(), trial_id),
        )
    return {
        "retryable": retryable,
        "state": new_state,
        "attempts": attempts,
        "exclude_reason": exclude_reason,
    }
