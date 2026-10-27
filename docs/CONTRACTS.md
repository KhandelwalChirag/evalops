# Contracts — Phase 0

**Status:** design draft, normative for new code.
**Scope:** the six interfaces that separate the measurement kernel from the
control plane. Existing modules keep their public APIs until migrated; anything
new is written against these contracts.
**Implementation:** [`evalops/contracts/`](../evalops/contracts/) with contract
tests in [`tests/test_contracts.py`](../tests/test_contracts.py).

The kernel does not change because the product grows around it. These contracts
are how that stays true.

---

## 0. Conventions

| Rule | Detail |
|---|---|
| Canonical JSON | UTF-8, sorted keys, no `NaN`/`Infinity`; hashes use `hash_json` (the existing canonical form). |
| Versioning | Every top-level contract carries `schema_version` (integer). Unknown fields are rejected, matching `Task.from_dict`. |
| IDs | Prefixed, opaque, stable: `proj_`, `harn_`, `rec_`, `run_`, `trial_`, `grp_`, `node_`, `lease_`, `ckpt_`, `act_`, `evt_`. |
| Time | UTC epoch seconds, float. |
| Secrets | Contracts carry **references only** (`secret://…`, env-var names). No key material, ever. |
| Content addressing | Frozen artifacts are identified by SHA-256 over canonical JSON. `*_id` is a short prefix; the full hash is the identity. |
| Immutability | A frozen contract is never edited. A change creates a new content hash and a new ID. |
| Local-first | Every contract works with local files, SQLite, and one Docker node. Service backends (Postgres, S3, remote nodes) are adapters, not rewrites. |
| Idempotency | Create operations accept an `idempotency_key`; replaying it returns the original object. |

The three hard rules that no contract may weaken:

1. **No contract can mutate a task, test, verifier, or gold payload.** Repair
   creates a new recipe; it never edits measurement material.
2. **Every run cites frozen hashes** for the harness manifest, recipe, and
   benchmark version. A run with a mutable dependency is not a run.
3. **Capacity exhaustion queues; impossibility excludes.** "No room right now"
   is not a failure class.

---

## 1. `HarnessManifest`

**Purpose:** a declarative, reviewable description of how to run a customer's
harness headlessly. It is the output of the onboarding agent and the input to
the trial executor. It replaces hand-written adapter code for the common case.

**Producer:** onboarding agent. **Consumer:** planner, trial executor, report.
**Only frozen manifests may appear in a `RunSpec`.**

### 1.1 Schema

```json
{
  "schema_version": 1,
  "manifest_id": "harn_7f3c1a9b2d4e",
  "content_hash": "sha256:…",
  "status": "frozen",
  "name": "codex-cli",
  "version": "2026.10.1",
  "source": {
    "repo_url": "https://github.com/example/harness",
    "commit": "9f2c…",
    "subdir": ".",
    "license": "Apache-2.0"
  },
  "install": {
    "kind": "pip",
    "command": "python3 -m pip install --quiet --break-system-packages -e .",
    "workdir": "/workspace/harness",
    "timeout_s": 900,
    "cache_key": "pip-9f2c"
  },
  "entrypoint": {
    "command_template": "harness run --non-interactive --instruction {instruction} --model {model} --base-url {base_url} --max-steps {max_steps}",
    "workdir": "/workspace",
    "shell": true,
    "env": {
      "OPENAI_API_KEY": "{api_key}",
      "OPENAI_BASE_URL": "{base_url}"
    },
    "timeout_s": 900
  },
  "model_contract": {
    "api": "openai-chat",
    "base_url_env": "OPENAI_BASE_URL",
    "api_key_env": "OPENAI_API_KEY",
    "model_env": "HARNESS_MODEL"
  },
  "headless": {
    "stdin": "closed",
    "tty": false,
    "non_interactive_flags": ["--non-interactive"],
    "exit_after_run": true
  },
  "artifacts": {
    "collect": [
      {"path": "/workspace", "required": true, "mode": "diff"}
    ],
    "max_bytes": 536870912
  },
  "capabilities": {
    "resume": "none",
    "network": true,
    "max_steps": 60,
    "timeout_s": 900,
    "multi_container": false,
    "gpu": false
  },
  "resources": {
    "cpus": 2,
    "memory_mb": 4096,
    "disk_mb": 10240,
    "gpus": 0
  },
  "health": {
    "version_command": "harness --version",
    "smoke_command": "harness run --help"
  },
  "metadata": {}
}
```

### 1.2 Field rules

| Field | Rule |
|---|---|
| `source.commit` | Resolved 40-hex SHA. Tags are resolved at proposal time; a tag is never stored as the identity. |
| `install.command` | Shell command, run once in a probe sandbox. Must be cacheable by `cache_key`. |
| `entrypoint.command_template` | Only these placeholders: `{instruction}`, `{model}`, `{base_url}`, `{api_key}`, `{max_steps}`, `{workdir}`, `{task_dir}`. Unknown placeholders are a validation error. The runner quotes `{instruction}`, `{model}`, and `{base_url}` with `shlex.quote`. |
| `entrypoint.env` | Values are literal, `{base_url}`/`{api_key}` placeholders, or `secret://…`. Never a real key. |
| `headless.stdin` | `closed` or `empty`. A harness that requires a TTY fails onboarding. |
| `capabilities.resume` | A **claim**, verified by gates. `none` unless proven. |
| `capabilities.network` | If `false`, the sandbox runs with no egress and the model gateway is reached through the declared internal route. |
| `artifacts.collect` | Only declared paths cross the agent/verifier boundary. `mode` is `diff` (patch mode) or `copy` (artifact mode). |
| `resources` | Hard limits for the sandbox group. If a task declares more, the greater value wins and the manifest records the increase. |

### 1.3 Lifecycle

```
draft → proposed → gated → frozen → superseded
                    ↘ rejected (evidence retained)
```

A manifest is frozen only when the `HarnessGateReport` has no failing required
checks. A later commit is a new manifest, not an edit.

### 1.4 `HarnessGateReport`

```json
{
  "schema_version": 1,
  "manifest_id": "harn_…",
  "checks": [
    {"id": "clone", "required": true, "status": "pass", "detail": "…", "evidence": "sha256:…", "duration_s": 1.2},
    {"id": "install", "required": true, "status": "pass", "detail": "…", "evidence": "sha256:…", "duration_s": 42.0},
    {"id": "build_reproducible", "required": true, "status": "pass", "detail": "two builds, identical digest", "evidence": "sha256:…", "duration_s": 180.0},
    {"id": "headless_boot", "required": true, "status": "pass", "detail": "no TTY, exit 0", "evidence": "sha256:…", "duration_s": 3.0},
    {"id": "one_task", "required": true, "status": "pass", "detail": "task completed, transcript captured", "evidence": "sha256:…", "duration_s": 120.0},
    {"id": "gateway_transcript", "required": true, "status": "pass", "detail": "every model call seen by gateway", "evidence": "sha256:…", "duration_s": 0.0},
    {"id": "clean_exit", "required": true, "status": "pass", "detail": "no orphan processes", "evidence": "sha256:…", "duration_s": 0.0},
    {"id": "no_task_mutation", "required": true, "status": "pass", "detail": "task/test/verifier tree unchanged", "evidence": "sha256:…", "duration_s": 0.0},
    {"id": "resources_declared", "required": true, "status": "pass", "detail": "cpus/memory/timeout present", "evidence": "sha256:…", "duration_s": 0.0}
  ],
  "verdict": "pass",
  "created_at": 0.0
}
```

Required checks are fixed. A manifest cannot opt out of them. Onboarding may
add checks; it may not remove one.

### 1.5 What the onboarding agent may and may not do

**May:** clone, read docs/CI/package metadata, run probe commands in a
throwaway sandbox, propose a manifest and recipe diff, propose a recipe repair.

**May not:** edit task content, tests, verifiers, or gold; author a verifier;
install dependencies that change task semantics; declare success without the
gate report.

If a harness genuinely needs custom logic, the agent proposes a small adapter
plugin. That is the exception, reviewed and frozen like any other artifact.

---

## 2. `EnvironmentRecipe`

**Purpose:** the frozen, composed execution environment for one task under one
harness. It separates what the benchmark owns from what the harness adds, so a
harness update does not silently invalidate task health or checkpoints.

**Composition:**

```
TaskEnvironment (benchmark-owned, immutable)
        +
HarnessManifest (customer-owned, frozen)
        +
ExecutionPolicy (resources, network, timeout)
        =
EnvironmentRecipe (content-addressed)
```

### 2.1 Schema

```json
{
  "schema_version": 1,
  "recipe_id": "rec_4b9e0c2a1f7d",
  "spec_digest": "sha256:…",
  "env_digest": "sha256:…",
  "resolved_image_digest": "sha256:…",
  "task_env": {
    "task_id": "session-window-debug",
    "task_fingerprint": "sha256:…",
    "benchmark": "terminal-bench",
    "benchmark_version": "2.0.3",
    "image": {
      "base": null,
      "dockerfile": "environment/Dockerfile",
      "build_context": "/benchmarks/terminal-bench/tasks/session-window-debug",
      "image_tag": "evalops-task-…"
    },
    "setup": [
      {"command": "apt-get update && apt-get install -y …", "timeout_s": 600}
    ],
    "workdir": "/app",
    "seed": {"files": {"path/to/file": "contents"}},
    "verification": {
      "mode": "artifact",
      "copy_paths": ["/app"],
      "verify_command": "bash /tests/test.sh",
      "verdict_file": "/logs/verifier/reward.txt"
    }
  },
  "harness": {
    "manifest_id": "harn_…",
    "manifest_hash": "sha256:…",
    "install": {"kind": "pip", "command": "…", "workdir": "/workspace", "timeout_s": 900},
    "entrypoint": {"command_template": "…", "workdir": "/workspace", "env": {}},
    "artifacts": {"collect": [{"path": "/workspace", "required": true, "mode": "diff"}]}
  },
  "policy": {
    "network": {"mode": "none", "allow": []},
    "resources": {"cpus": 2, "memory_mb": 4096, "disk_mb": 10240},
    "timeout_s": 900
  },
  "parent_recipe_id": null,
  "repair_reason": null,
  "created_at": 0.0,
  "created_by": "onboarding-agent"
}
```

### 2.2 Identity and invalidation

- `spec_digest = hash(task_env + harness_overlay + policy)`.
- `recipe_id = "rec_" + spec_digest[:12]`.
- `env_digest = hash(spec_digest + resolved_image_digest)`. The resolved image
  digest is filled in after the first successful build; until then it is empty.
- A checkpoint is valid only when `checkpoint.env_digest == recipe.env_digest` **and**
  `checkpoint.manifest_hash == recipe.harness.manifest_hash`.
- A repair creates a new recipe with `parent_recipe_id` and `repair_reason`.
  Old checkpoints are rejected, not migrated.
- The task environment is immutable. The harness overlay is immutable once the
  manifest is frozen. The policy may only be tightened by the run cap, never
  loosened beyond the manifest/task declaration.

### 2.3 Migration note

The current `evalops.core.recipe.Recipe` is the seed for this contract, but it
conflates task setup, harness install, and adapter identity. Split it:

| Current `Recipe` field | New home |
|---|---|
| `base_image`, `build_context`, `dockerfile`, `image_tag`, `setup`, `test_command`, `workdir`, `seed_files`, `manage_git` | `task_env` |
| `adapter`, `adapter_version` | `harness.manifest_id` / `manifest_hash` |
| `network`, `timeout_seconds`, `resources` | `policy` (with task declaration as a floor) |
| `metadata` | provenance only; never identity |

Keep `Recipe.hash()` as a compatibility shim until all callers use
`EnvironmentRecipe`.

---

## 3. `RunSpec`

**Purpose:** the immutable unit the control plane accepts and the planner
estimates. It is not a manifest and not a job; it is the requested measurement.

### 3.1 Schema

```json
{
  "schema_version": 1,
  "run_id": "run_…",
  "project_id": "proj_…",
  "harness_manifest_id": "harn_…",
  "recipe_id": "rec_…",
  "benchmark": {
    "name": "terminal-bench",
    "version": "2.0.3",
    "digest": "sha256:…",
    "source": "https://github.com/harbor-framework/terminal-bench",
    "task_ids": ["session-window-debug", "embedding-drift-monitor"],
    "verifier_mode": "artifact"
  },
  "models": [
    {
      "id": "vendor/model",
      "label": "model-a",
      "base_url_secret_ref": "secret://projects/proj_…/endpoints/model-a",
      "api_key_secret_ref": "secret://projects/proj_…/keys/model-a",
      "params": {"temperature": 0}
    }
  ],
  "trials_per_task": 3,
  "budget": {
    "max_usd": 25.0,
    "max_agent_steps": 60,
    "max_wall_clock_s": 3600
  },
  "concurrency": {
    "max_trials": 8,
    "max_per_node": 4,
    "node_selector": {"labels": {"arch": "x86_64"}}
  },
  "retries": {"max_infra": 2, "max_verifier": 1},
  "baseline_run_id": null,
  "schedule": null,
  "retention_days": 30,
  "idempotency_key": "client-generated",
  "metadata": {}
}
```

### 3.2 Derived `RunPlan`

The planner returns a plan before any container is created:

```json
{
  "schema_version": 1,
  "run_id": "run_…",
  "resolved_tasks": [{"task_id": "…", "recipe_id": "rec_…", "health": "ok"}],
  "estimated_cost_usd": 18.40,
  "estimated_wall_clock_s": 2400,
  "node_requirements": {"cpus": 8, "memory_mb": 16384, "max_containers": 8},
  "warnings": ["task X is unpaired with the baseline"],
  "budget_ok": true
}
```

### 3.3 Validation rules

- `harness_manifest_id` must reference a **frozen** manifest.
- `recipe_id`, when supplied, must match the planner's composition; otherwise
  the planner composes it and records the result.
- `benchmark.digest` must match the resolved benchmark manifest (task set +
  verifier material + loader version), so "the same benchmark" is a hash, not a
  name.
- `benchmark.task_ids` are sorted before persistence; the same set always
  selects the same subset.
- `budget.max_usd > 0`; the estimated cost must be ≤ the cap or the run is
  rejected with the estimate, not silently truncated.
- At least one model; each model must resolve a key and a base URL.
- No secret values in the spec.
- Once created, only `status`, `labels`, and `schedule` may change. Any change
  to the measurement creates a new `run_id`.
- The server persists `spec_hash = hash(spec)`; it is the identity of the
  measurement, not the display name of the run.
- `baseline_run_id`, when present, must use the same benchmark version and the
  same task set; otherwise the comparison is unpaired and the plan warns.

---

## 4. `SandboxGroup` and `NodeManager`

**Purpose:** one trial gets one ephemeral group of one or more containers; a
node manager decides where it runs and guarantees cleanup. This is the layer
that replaces "threads around `DockerProvider.create()`".

### 4.1 `SandboxGroup`

```python
class SandboxGroup(Protocol):
    group_id: str
    trial_id: str
    recipe_id: str
    node_id: str
    state: GroupState
    primary: Sandbox
    services: Mapping[str, Sandbox]

    def exec(self, cmd: str, *, service: str = "primary",
             timeout: int = 300, cwd: str | None = None) -> ExecResult: ...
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

`GroupState`:

```
REQUESTED → RESERVED → CREATING → PROVISIONING → READY → RUNNING
                │                        │                   │
                └──────────────► FAILED ◄┘                   │
                                                            ▼
                                                       COLLECTING
                                                            │
                                                            ▼
                                                       DESTROYING → DESTROYED
```

Invariants:

- **One group per trial.** Never pooled, never reused across trials or phases.
- **Every container carries labels:** `evalops.run`, `evalops.trial`,
  `evalops.purpose` (`agent`, `verify`, `gate`), `evalops.node`, `evalops.group`.
- **`destroy()` is idempotent and final.** Every exit path calls it: success,
  failure, timeout, cancellation, controller shutdown.
- **No host network by default.** No Docker socket, no host PID namespace, no
  writable host mounts unless the recipe declares them.
- **The group is the unit of resource reservation and the unit of the lease.**
  Verifier containers count against the group's budget.
- **Stats are sampled**, not inferred: CPU, memory, pids, network, disk, and
  `oom_killed`.

### 4.2 `Node` and `NodeManager`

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

```json
{
  "node_id": "node_local_1",
  "kind": "local",
  "endpoint": "unix:///var/run/docker.sock",
  "labels": {"arch": "x86_64", "os": "linux", "runtime": "docker"},
  "capacity": {"cpus": 16, "memory_mb": 65536, "disk_mb": 204800, "max_containers": 16},
  "allocatable": {"cpus": 14, "memory_mb": 57344, "disk_mb": 180000, "max_containers": 14},
  "status": "ready",
  "last_heartbeat": 0.0,
  "agent_version": "1"
}
```

`CapacityDecision` keeps the two failure kinds separate:

```json
{
  "schema_version": 1,
  "status": "temporary",
  "reason": "all nodes at capacity: 14/14 containers, 57344/65536 MB reserved",
  "retry_after_s": 30,
  "blocking_nodes": ["node_local_1"]
}
```

`status` is `temporary` (queue and retry) or `impossible` (exclude with the
numbers in the reason, e.g. a task asking for 64 CPUs on a 16-CPU node pool).

Placement algorithm:

1. Filter by resource requirements, labels, network mode, and architecture.
2. Score by free capacity, image locality, and declared cost.
3. Reserve atomically. `temporary` leaves the trial `PENDING`; `impossible`
   excludes it with the requirement and the pool's maximum.
4. Create the group with a timeout. On failure, release the reservation and
   classify the trial as `INFRA_SANDBOX` (retryable).
5. Heartbeat while the group is alive. Lease expiry → mark the group lost,
   destroy orphans, requeue the trial.

### 4.3 Container lifecycle requirements

| Requirement | Why |
|---|---|
| Startup reconciliation | List containers by `evalops.run` labels and remove orphans from a previous process. A killed CLI currently leaves `sleep infinity` containers behind. |
| Periodic GC | Remove groups past `expires_at`, failed groups, and exited verifier containers. |
| Single-flight image builds | Current `_ensure_image()` has a check-then-build race; N workers can build the same tag concurrently. Lock per `(node, image_tag)`. |
| Image cache | Build once per node, reuse across trials. Cache key is the content hash, not the tag alone. |
| Verifier accounting | A trial uses an agent group and a verifier group. Capacity math must include both. |
| Log capture | Container logs are evidence; collect on failure and optionally on success. |
| Graceful drain | Stop admitting new groups; let active groups finish or checkpoint; then destroy. |
| Multi-container groups | Design for compose-style tasks now; v1 may create one container. The group interface is the seam. |
| Remote node agent | A remote node runs the same container runtime; SSH is only transport. A directory-over-SSH runner is not a node. |

---

## 5. `Lease` and `Checkpoint`

**Purpose:** make trial ownership explicit and make requeue/resume safe. Without
these two, "auto-repair" is a restart with extra steps.

### 5.1 `Lease`

```json
{
  "schema_version": 1,
  "lease_id": "lease_…",
  "trial_id": "trial_…",
  "run_id": "run_…",
  "node_id": "node_local_1",
  "group_id": "grp_…",
  "holder_id": "worker_3",
  "fence": 7,
  "attempt": 2,
  "acquired_at": 0.0,
  "heartbeat_at": 0.0,
  "expires_at": 0.0,
  "status": "ACTIVE"
}
```

States: `ACTIVE → RELEASED | EXPIRED | REVOKED`.

Rules:

- TTL is short (default 60 s); heartbeat every 15 s.
- Only the holder may mutate the trial. `fence` is monotonic and is included in
  every write, so a stale holder cannot overwrite a requeued trial.
- Expiry → the trial returns to `PENDING`, the group is destroyed, and the
  attempt is recorded.
- Release on every terminal state, including exclusion and cancellation.
- A lease is scoped to one `SandboxGroup`; a new group needs a new lease.

### 5.2 `Checkpoint`

```json
{
  "schema_version": 1,
  "checkpoint_id": "ckpt_…",
  "trial_id": "trial_…",
  "attempt": 1,
  "env_digest": "sha256:…",
  "manifest_hash": "sha256:…",
  "kind": "TRIAL_BOUNDARY",
  "state": {
    "phase": "COLLECTING",
    "step_index": null,
    "transcript_offset": 0
  },
  "workspace": {
    "kind": "tar",
    "artifact_sha": "sha256:…",
    "size": 123456
  },
  "harness_state": {
    "kind": "none",
    "artifact_sha": null
  },
  "resume_mode": "none",
  "created_at": 0.0
}
```

Rules:

- `kind` is `TRIAL_BOUNDARY` or `MID_TRIAL`.
- A checkpoint is valid only for the exact `env_digest` and `manifest_hash` that
  produced it. A repair produces a new digest → old checkpoints are rejected.
- `resume_mode` mirrors the manifest claim: `none`, `checkpoint_only`, `full`.
  A checkpoint with `resume_mode: none` is a **restart source**, not a resume.
- Restore order: verify blob hashes → restore workspace → restore harness state
  (if any) → replay/attach the transcript → resume from `state.phase`.
- A rejected checkpoint emits `checkpoint.rejected` with the reason and the
  trial restarts clean. It never silently falls back to a stale environment.
- Checkpoints are content-addressed and immutable.

**Phasing:** ship `TRIAL_BOUNDARY` first. It is enough to make requeue cheap.
`MID_TRIAL` only for manifests that declare and pass a resume gate.

---

## 6. `Action` and `Event`

**Purpose:** make every intervention attributable, idempotent, and auditable.
The event log is the truth; actions are commands against it.

### 6.1 `Event`

```json
{
  "schema_version": 1,
  "seq": 142,
  "ts": 0.0,
  "event_id": "evt_…",
  "run_id": "run_…",
  "trial_id": "trial_…",
  "node_id": "node_local_1",
  "kind": "trial.state",
  "actor": {"type": "system", "id": "orchestrator"},
  "data": {"from": "RUNNING", "to": "COLLECTING"}
}
```

`kind` namespaces:

`run.*`, `trial.*`, `sandbox.*`, `node.*`, `lease.*`, `checkpoint.*`,
`health.*`, `budget.*`, `verifier.*`, `evidence.*`, `action.*`, `onboarding.*`.

Rules:

- Append-only, monotonic `seq` per run, fsync on write. Sequence allocation is
  atomic in the store (or guaranteed by a single writer per run); `seq` is
  never reused after a restart.
- No secrets. No raw model prompts in events; the transcript is a content
  artifact, referenced by hash.
- Replayable: the current state of a run, trial, lease, or group is a projection
  of events.
- JSONL export remains the portable form; a service backend (Postgres or a log)
  implements the same interface.

### 6.2 `Action`

```json
{
  "schema_version": 1,
  "action_id": "act_…",
  "run_id": "run_…",
  "trial_id": "trial_…",
  "task_id": "session-window-debug",
  "type": "REQUEUE",
  "actor": {"type": "rule", "id": "lease-expired"},
  "reason": "lease expired after 60s; container group destroyed",
  "payload": {"attempt": 2, "checkpoint_id": "ckpt_…"},
  "created_at": 0.0,
  "status": "PROPOSED",
  "result": null,
  "evidence_refs": ["sha256:…"],
  "episode_id": "ep_…"
}
```

`type` (the complete lattice; no other verb exists):

`NONE`, `RESTART_TRIAL`, `REBUILD_ENV`, `RAISE_TIMEOUT`, `REQUEUE`,
`QUARANTINE_TASK`, `ESCALATE`, `PAUSE`, `KILL`, `PROPOSE_RECIPE_PATCH`.

| Type | Autonomy | Rule |
|---|---|---|
| `RESTART_TRIAL`, `REQUEUE`, `RAISE_TIMEOUT` | Auto, bounded | Retry budget; timeout ceiling; record attempt. |
| `REBUILD_ENV` | Auto, bounded | Rebuild from the **frozen** recipe; new digest; old checkpoints invalid. |
| `QUARANTINE_TASK` | Auto | Reason required; exclusion appears in the report. |
| `PAUSE`, `KILL` | Auto | Budget/safety only; deterministic. |
| `ESCALATE` | Auto | Human queue; does not change the measurement. |
| `PROPOSE_RECIPE_PATCH` | **Proposal only** | Never auto-applied; goes through onboarding gates. |

States: `PROPOSED → APPROVED → EXECUTING → SUCCEEDED | FAILED`,
`PROPOSED → REJECTED`.

Executor rules:

- `action_id` is unique; execution is idempotent.
- Every transition emits `action.*` with actor, before/after, and evidence.
- The executor has access to the queue, node manager, and checkpoint store —
  not to task content, tests, verifiers, or gold.
- An LLM actor may only produce `ESCALATE` or `PROPOSE_RECIPE_PATCH` in v1.
  Rules may produce any autonomous verb.
- The automation audit is derived from events, never from an agent's
  self-report.

---

## 7. State machines

### Trial

```
PENDING → PROVISIONING → READY → RUNNING → COLLECTING → VERIFYING → VERDICT
   ↑            │            │         │            │            │
   │            ▼            ▼         ▼            ▼            ▼
   └────── INFRA_FAILED ─────────────────────────────────────────┘
                                │
                                ▼
                               DEAD (excluded, with reason)
```

`PENDING` includes "queued for capacity". Lease acquisition happens on the
transition to `PROVISIONING`. A lost lease returns the trial to `PENDING`.

### Run

```
DRAFT → PLANNED → QUEUED → RUNNING → COMPLETED
                        │        │
                        │        ├→ PAUSED → RUNNING
                        │        ├→ CANCELLED
                        │        └→ FAILED
                        └→ CANCELLED
```

### Group / Lease / Action

See §4 and §6. The key rule: a group is destroyed before a lease is released,
and a checkpoint is written before either.

---

## 8. Cross-contract invariants

1. **Kernel invariant.** No contract can mutate a task, test, verifier, or gold
   payload. This is enforced by the absence of verbs, not by policy text.
2. **Frozen references.** Every run cites `harness_manifest.content_hash` and
   `recipe.env_digest`. Mutable references are rejected.
3. **One group, one active lease per trial.** A trial with two live groups is a
   bug, not a warning.
4. **Queue, don't exclude.** Temporary capacity shortage leaves the trial
   `PENDING`; only an impossible requirement is excluded.
5. **Secrets are references.** No contract, event, report, or bundle contains a
   key.
6. **Every intervention is an action; every action is an event.** No side
   effect outside the event stream.
7. **Unknown fields are rejected.** Forward compatibility is a new
   `schema_version`, not silent tolerance.
8. **Content addressing everywhere.** A checkpoint, artifact, manifest, or
   recipe is identified by its hash.
9. **Local-first.** The contracts run on one machine with Docker, SQLite, and a
   filesystem. The service backends are adapters.
10. **The kernel is not in the repair path.** The verifier does not know an
    action exists; it grades the artifacts it receives.

---

## 9. Migration map

| Current module / type | Target | Action |
|---|---|---|
| `core/models.RunConfig` | `RunSpec` + queue records | Split immutable request from mutable status. |
| `core/recipe.Recipe` | `EnvironmentRecipe` | Split task env, harness overlay, policy; keep `hash()` shim. |
| `adapters.HarnessAdapter` | `HarnessManifest` + manifest runner | Keep `mini-swe-agent` as a built-in manifest; keep Python adapters as an escape hatch. |
| `exec.base.ExecutionProvider` | `NodeDriver` behind `NodeManager` | `create()` becomes reserve → create group; no scheduling in the driver. |
| `exec.base.Sandbox` | `SandboxGroup` (single-container first) | Keep `Sandbox` as the per-container primitive. |
| `exec.ssh.SSHSandbox` | remote `NodeAgent` | Directory-over-SSH is a transport, not an execution provider for scored runs. |
| `orchestrator/run.py` | `RunController` + `TrialQueue` | Move scheduling and placement out; keep finalization. |
| `orchestrator/trial.py` | `TrialExecutor` | Add lease/heartbeat/checkpoint hooks; keep verification calls. |
| `supervisor/actions.Action` | `Action` contract | Add actor/status/result/episode; wire an executor. |
| `core/events.EventLog` | `EventStore` (JSONL, then DB) | Keep JSONL export; make multi-process safe. |
| `core/evidence.ArtifactStore` | `ContentStore` (local, S3) | Keep hash layout; add backend interface. |
| `report/*`, `site.py` | projections of `EventStore` | No behavior change; stop adding product surface. |

---

## 10. Phase 0 acceptance harness

The contracts are correct only if this run works end to end:

1. `POST /v1/projects/{id}/harnesses:onboard` with an unseen repo + commit.
2. The onboarding agent produces a manifest + recipe; all required gates pass.
3. `POST /v1/runs` with a `RunSpec` for 5 tasks, 4 concurrent containers.
4. One task is planted with an OOM; one model call is planted with a 429.
5. The monitor requeues the OOM trial and backs off the 429; both are disclosed.
6. One task is genuinely too large for the node and is queued, not excluded;
   when a larger node is added, it runs.
7. Kill the controller mid-run; restart; no orphan containers remain and the
   queued work resumes.
8. The run completes with a score, exclusions, recovery audit, cost, and a
   verified evidence bundle.
9. `GET /v1/runs/{id}/events` replays the entire run, including every action.

Required contract tests:

- unknown field rejection and schema version handling;
- manifest freeze cannot be edited; new commit → new hash;
- recipe digest changes when harness install or policy changes;
- checkpoint rejected when `env_digest` differs;
- lease expiry requeues and fences stale writers;
- action executor is idempotent;
- orphan GC removes labeled containers only;
- secrets never appear in any serialized contract, event, or bundle.

---

## 11. Open questions

1. **Event store:** Postgres from day one, or SQLite + JSONL until multi-node?
2. **Checkpoint mechanism:** workspace tar, overlay snapshot, or harness-native
   session state? The contract supports all three; the default needs a spike.
3. **Multi-container depth:** compose-compatible subset vs. arbitrary sidecars.
4. **Remote node transport:** agent HTTP over a private network, or SSH-tunneled
   agent? The node API is the same either way.
5. **Tenancy and billing:** when do projects become orgs, and when do metered
   events become invoices?
6. **Benchmark licensing:** provenance registry before any hosted public
   benchmark run.
