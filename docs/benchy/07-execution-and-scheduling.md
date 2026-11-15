# 07 — Execution and scheduling

**Status:** normative design
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md), [06-benchmarks-and-models.md](06-benchmarks-and-models.md)

---

## 1. Principles

1. **One trial, one fresh sandbox group.** Never pooled, never reused.
2. **The verifier is a separate fresh sandbox.**
3. **The scheduler owns placement; the provider owns mechanics.**
4. **Capacity exhaustion queues; impossible requirements exclude.**
5. **Every exit path destroys the group.**
6. **Every container is labeled for reconciliation.**
7. **Remote providers implement the same contract as local Docker.**

---

## 2. Provider contracts

### 2.1 SandboxGroup

```python
class SandboxGroup(Protocol):
    group_id: str
    trial_id: str
    recipe_id: str
    node_id: str
    state: GroupState
    primary: Sandbox
    services: Mapping[str, Sandbox]

    def exec(self, cmd: str, *, service: str = "primary", timeout: int = 300,
             cwd: str | None = None) -> ExecResult: ...
    def put_text(self, path: str, content: str, *, service: str = "primary") -> None: ...
    def get_text(self, path: str, *, service: str = "primary") -> str: ...
    def exists(self, path: str, *, service: str = "primary") -> bool: ...
    def tree_hash(self, path: str | None = None, *, service: str = "primary") -> str: ...
    def diff(self, *, service: str = "primary") -> str: ...
    def apply_patch(self, patch: str, *, service: str = "primary") -> None: ...
    def copy_out(self, path: str, host_dir: str, *, service: str = "primary") -> list[str]: ...
    def copy_in(self, path: str, host_path: str, *, service: str = "primary") -> None: ...
    def stats(self) -> GroupStats: ...
    def logs(self, *, service: str = "primary", tail: int = 200) -> str: ...
    def checkpoint(self) -> CheckpointRef: ...
    def destroy(self) -> None: ...
```

Invariants:

- Labels: `benchy.managed`, `benchy.run`, `benchy.trial`,
  `benchy.purpose`, `benchy.node`, `benchy.group`.
- `destroy()` is idempotent and final.
- No host network by default.
- No Docker socket, no host PID namespace, no writable host mounts unless the
  recipe declares them.
- Verifier containers count against the group's capacity.
- Stats are sampled, not inferred.

### 2.2 NodeManager

```python
class NodeManager(Protocol):
    def register(self, node: Node) -> None: ...
    def deregister(self, node_id: str) -> None: ...
    def nodes(self, labels: Mapping[str, str] | None = None) -> list[Node]: ...
    def reserve(self, req: PlacementRequest) -> Placement | CapacityDecision: ...
    def release(self, placement: Placement) -> None: ...
    def create_group(self, placement: Placement, recipe: EnvironmentRecipe) -> SandboxGroup: ...
    def groups(self, run_id: str | None = None) -> list[SandboxGroup]: ...
    def gc(self) -> GcReport: ...
    def drain(self, node_id: str) -> None: ...
```

`CapacityDecision` has two kinds:

- `temporary` — queue and retry (`retry_after_s`).
- `impossible` — exclude with the numbers in the reason.

---

## 3. Nodes

```json
{
  "node_id": "node_local_1",
  "kind": "local",
  "endpoint": "unix:///var/run/docker.sock",
  "labels": { "arch": "x86_64", "os": "linux", "runtime": "docker" },
  "capacity": { "cpus": 16, "memory_mb": 65536, "disk_mb": 204800, "max_containers": 16 },
  "allocatable": { "cpus": 14, "memory_mb": 57344, "disk_mb": 180000, "max_containers": 14 },
  "status": "ready",
  "last_heartbeat": 0.0,
  "agent_version": "1"
}
```

Local node capacity comes from `os.cpu_count()` and `/proc/meminfo` on Linux;
on other platforms, use conservative defaults and declare the assumption.

---

## 4. Queue and leases

### 4.1 Queue

- DB-backed; `SELECT … FOR UPDATE SKIP LOCKED` on Postgres.
- SQLite local mode uses a single writer and `BEGIN IMMEDIATE`.
- Jobs are trials; the queue is a projection of `PENDING` trials + attempts.
- A job carries `idempotency_key` and `attempt`.
- Dead-letter state after max attempts, with a reason.

### 4.2 Lease

- Acquired on `PENDING → PROVISIONING`.
- TTL 60s; heartbeat every 15s.
- `fence` is monotonic and included in every write.
- Expiry → trial returns to `PENDING`; group destroyed; attempt recorded.
- Release on every terminal state.
- A lease is scoped to one group.

### 4.3 Fencing

A stale worker cannot write to a requeued trial:

```sql
UPDATE trials
SET state = ?, ...
WHERE trial_id = ? AND lease_fence = ?
```

If the row count is 0, the write is stale and must be rejected.

---

## 5. Placement

Algorithm:

1. Filter nodes by:
   - CPU/memory/disk/GPU
   - max containers
   - labels (arch, runtime, region)
   - network mode
2. Score by:
   - free capacity
   - image locality
   - declared cost
   - affinity/anti-affinity
3. Reserve atomically.
4. Create the group with a timeout.
5. On failure, release and classify `INFRA_SANDBOX` (retryable).
6. Heartbeat while alive.
7. Lease expiry → mark lost, destroy orphans, requeue.

Capacity rules:

- “No room right now” → `PENDING`, not a failure.
- “Task needs more than any node has” → exclude with numbers.
- Never run under-provisioned.

---

## 6. Autoscaling

### Local mode

No cloud autoscaling. Concurrency is limited by host capacity and `max_workers`.

For a **new run**, guided setup resolves a concurrency at plan/review time from
`GET /system/capacity` when the user leaves concurrency blank. The reviewed
value carries provenance (`recommended`, `explicit`, or `default`) and a reason
naming the limiting resource. An explicit user value always wins. Once the run
is planned or running its sealed spec is never rewritten; changing the worker
limit is a separate `POST /system/capacity:apply` action that requires explicit
confirmation (`confirm: true` when applying the recommendation).

### Remote mode

Policy inputs:

- queue depth and age
- idle slots
- CPU/memory pressure
- provider quota
- cost ceiling
- cooldown

Rules:

- Scale up when `queued > idle` for 30s and budget allows.
- Scale down after 10 minutes idle.
- Checkpoint before preemption.
- Max nodes and max USD are hard limits.
- Never scale a task above its declared resources.
- Scale down is graceful: drain, finish/checkpoint, destroy.

Autoscaler emits `node.*` and `action.*` events. Every scale decision has a
reason.

---

## 7. Sandbox lifecycle

| Phase | Action |
|---|---|
| REQUESTED | reservation |
| RESERVED | capacity held |
| CREATING | pull/build image |
| PROVISIONING | create container(s), seed files, setup |
| READY | tree hash recorded |
| RUNNING | agent execution |
| COLLECTING | diff/artifacts |
| VERIFYING | separate group |
| DESTROYING | stop/remove |
| DESTROYED | idempotent final |

Cleanup requirements:

- startup reconciliation by labels
- periodic GC for expired/failed groups
- single-flight image builds per `(node, image_tag)`
- image cache keyed by content hash
- verifier group accounted separately
- logs captured on failure
- graceful drain

---

## 8. Provider roadmap

| Provider | Priority | Notes |
|---|---|---|
| Local Docker | P0 | First and reference implementation |
| SSH | P1 | Remote directory runner; not a hard isolation boundary; document |
| Modal | P1 | First cloud sandbox provider |
| Nebius | P1/P2 | Compute + model endpoints; select per need |
| AWS | P2 | ECS/Fargate or EC2 + Docker |
| GCP | P2 | Cloud Run jobs or GCE |
| E2B / Daytona | P2 | Sandbox API providers |
| Kubernetes | P3 | Only if self-hosted enterprise requires it |

Each provider must pass:

- startup check
- fresh sandbox per trial
- parent-directory writes
- content-addressed tree hash
- path-preserving copy-out
- idempotent destroy
- missing paths fail loudly
- security profile (non-root, no host mounts, network policy)
- orphan reconciliation

---

## 9. Implementation contract

- `Scheduler` owns placement, reservation, leases, and retries.
- `NodeDriver` owns provider mechanics.
- `SandboxGroup` is the unit of resource reservation and lease.
- `LeaseStore` is transactional and fence-aware.
- `Gc` is idempotent and label-scoped.
- Every container has labels.
- Every provider has a conformance test suite.

---

## 10. Acceptance

- A local run with 3 concurrent tasks does not oversubscribe the host.
- A task bigger than the node is excluded with numbers, not run short.
- Killing the worker leaves no orphan containers after reconciliation.
- A remote provider passes the same conformance suite.
- Autoscaling scales up/down with a recorded reason.
- No two workers can execute the same trial.
