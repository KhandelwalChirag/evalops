# 03 — Domain model

**Status:** normative contract
**Owner:** engineering
**Depends on:** [02-architecture.md](02-architecture.md)

This document defines the entities, identifiers, state machines, events, and
invariants that core development implements. It intentionally reuses the
existing `evalops/contracts` concepts where they are sound.

---

## 1. Conventions

| Rule | Detail |
|---|---|
| IDs | Prefixed, opaque, stable: `proj_`, `src_`, `harn_`, `bmk_`, `task_`, `mdl_`, `run_`, `trial_`, `att_`, `grp_`, `node_`, `lease_`, `ckpt_`, `act_`, `evt_`, `agent_`, `prop_` |
| Time | UTC epoch seconds, float |
| Schema version | Every persisted/top-level object has `schema_version: int` |
| Immutability | Frozen objects are never edited; a change is a new content hash and id |
| Hashing | SHA-256 over canonical JSON (sorted keys, UTF-8, no NaN/Infinity) |
| Secrets | Contracts carry references (`secret://…`) or env-var names, never values |
| Unknown fields | Rejected at boundaries for versioned contracts |
| Deletion | Soft-delete only for user-facing objects; evidence is immutable |
| Money | USD as decimal/float in contracts; never mix price sources silently |

---

## 2. Entities

### Project

| Field | Type | Notes |
|---|---|---|
| `project_id` | string | `proj_…` |
| `name` | string | |
| `created_at` | float | |
| `settings` | object | retention, defaults |
| `schema_version` | int | |

### SourceRepo

| Field | Type | Notes |
|---|---|---|
| `source_id` | string | `src_…` |
| `project_id` | string | |
| `repo_url` | string | HTTPS or SSH URL |
| `commit` | string | resolved 40-hex SHA |
| `subdir` | string | default `.` |
| `license` | string | detected or declared |
| `created_at` | float | |

### HarnessManifest

See [05-harness-onboarding.md](05-harness-onboarding.md) and
`evalops/contracts/harness.py`.

| Field | Notes |
|---|---|
| `manifest_id` | `harn_…` |
| `content_hash` | SHA-256 of canonical payload |
| `status` | `draft`, `proposed`, `gated`, `frozen`, `superseded`, `rejected` |
| `source` | repo URL, commit, subdir, license |
| `install` | kind, command, workdir, timeout, cache key |
| `entrypoint` | command template, workdir, env, timeout |
| `model_contract` | API, base URL env, key env, model env |
| `headless` | stdin, tty, flags, exit behavior |
| `artifacts` | collect paths, max bytes |
| `capabilities` | resume, network, max steps, timeout, multi-container, gpu |
| `resources` | cpus, memory, disk, gpus |
| `health` | version/smoke commands |
| `metadata` | provenance only, never identity |

Rules:

- Only a `frozen` manifest may appear in a `RunSpec`.
- A new commit is a new manifest, not an edit.
- A manifest cannot opt out of required gates.

### Benchmark

| Field | Type | Notes |
|---|---|---|
| `benchmark_id` | string | `bmk_…` |
| `name` | string | e.g. `terminal-bench` |
| `version` | string | benchmark version |
| `source` | string | URL or registry ref |
| `license` | string | required for hosted use |
| `created_at` | float | |

### BenchmarkVersion

| Field | Type | Notes |
|---|---|---|
| `benchmark_version_id` | string | `bmkv_…` |
| `benchmark_id` | string | |
| `digest` | string | hash of task set + verifier material + loader version |
| `tasks` | list | task ids and fingerprints |
| `verifier_mode` | string | `patch` or `artifact` |
| `requirements` | object | cpus, memory, gpu, network |
| `provenance` | object | source, license, commit |
| `schema_version` | int | |

Rules:

- The same name with a different task set is a different `digest`.
- Task ids are sorted for deterministic subsets.
- A run cites the `digest`, not the display name.

### Task

| Field | Notes |
|---|---|
| `task_id` | stable within benchmark |
| `benchmark_version_id` | |
| `fingerprint` | hash of public task definition |
| `instruction` | public prompt |
| `environment` | image/build/setup/workdir/seed |
| `verification` | mode, copy paths, verify command, verdict file |
| `resources` | declared floor |
| `metadata` | category, difficulty, tags |

Gold data is **not** part of `Task`. It lives in the secret store and never
travels with the task.

### ModelEndpoint / Model

| Field | Notes |
|---|---|
| `endpoint_id` | `mep_…` |
| `provider` | `openrouter`, `nvidia-nim`, `openai-compatible`, `vllm` |
| `base_url` | |
| `api_key_ref` | secret reference |
| `models` | model ids and capabilities |
| `pricing` | input/output/cache per 1M tokens, source |
| `rate_limits` | optional |
| `created_at` | |

`Model` fields: `model_id`, `label`, `context_length`, `tools`, `reasoning`,
`tags`, `pricing`.

### RunSpec

The immutable request.

| Field | Notes |
|---|---|
| `run_id` | `run_…` |
| `project_id` | |
| `harness_manifest_id` | must be frozen |
| `benchmark_version_id` | must match digest |
| `models` | list of model refs (one per arm) |
| `task_ids` | sorted subset |
| `trials_per_task` | >= 1 |
| `budget` | max USD, max tokens, max wall-clock |
| `concurrency` | max trials, max per node |
| `retries` | max infra, max verifier |
| `verification` | repeats, policy |
| `baseline_run_id` | optional |
| `idempotency_key` | client-generated |
| `spec_hash` | hash of the measurement |
| `created_at` | |

Only `status`, `labels`, and `schedule` may change after creation.

### RunPlan

Derived before execution.

| Field | Notes |
|---|---|
| `run_id` | |
| `resolved_tasks` | task + recipe + health |
| `estimated_cost_usd` | |
| `estimated_wall_clock_s` | |
| `node_requirements` | cpus, memory, containers |
| `warnings` | unpaired baseline, unknown price, capacity |
| `budget_ok` | bool |
| `plan_hash` | hash of inputs |

### Run

| Field | Notes |
|---|---|
| `run_id` | |
| `spec_hash` | |
| `status` | `DRAFT`, `PLANNED`, `QUEUED`, `RUNNING`, `PAUSED`, `COMPLETED`, `FAILED`, `CANCELLED` |
| `created_at`, `started_at`, `finished_at` | |
| `summary` | projection |
| `recovery` | counts, resume mode |

### Trial

One `(task, model, trial_index)` unit.

| Field | Notes |
|---|---|
| `trial_id` | `trial_…` |
| `run_id` | |
| `task_id` | |
| `model_id` | |
| `trial_index` | |
| `state` | see state machine |
| `verdict` | `PASS`, `FAIL`, `ERROR`, null |
| `failure_class` | taxonomy |
| `excluded` | bool |
| `exclude_reason` | string |
| `attempts` | int |
| `cost_usd` | |
| `tokens` | prompt/completion |
| `duration_s` | |
| `env_digest` | |
| `manifest_hash` | |
| `evidence` | artifact name → sha |
| `verification` | repeats, agreement, confidence |

### Attempt

| Field | Notes |
|---|---|
| `attempt_id` | `att_…` |
| `trial_id` | |
| `attempt` | int |
| `state` | `PENDING`, `RUNNING`, `SUCCEEDED`, `FAILED`, `INTERRUPTED` |
| `failure_class` | |
| `reason` | |
| `started_at`, `finished_at` | |
| `idempotency_key` | |

### SandboxGroup

See [07-execution-and-scheduling.md](07-execution-and-scheduling.md).

| Field | Notes |
|---|---|
| `group_id` | `grp_…` |
| `trial_id` | |
| `recipe_id` | |
| `node_id` | |
| `state` | `REQUESTED`, `RESERVED`, `CREATING`, `PROVISIONING`, `READY`, `RUNNING`, `COLLECTING`, `DESTROYING`, `DESTROYED`, `FAILED` |
| `primary` | agent sandbox |
| `services` | optional sidecars |

### Node

| Field | Notes |
|---|---|
| `node_id` | `node_…` |
| `kind` | `local`, `ssh`, `cloud` |
| `endpoint` | |
| `labels` | arch, os, runtime, region, gpu |
| `capacity` | cpus, memory, disk, max containers |
| `allocatable` | available now |
| `status` | ready, draining, unhealthy, offline |
| `last_heartbeat` | |

### Lease

| Field | Notes |
|---|---|
| `lease_id` | `lease_…` |
| `trial_id`, `run_id`, `node_id`, `group_id` | |
| `holder_id` | worker |
| `fence` | monotonic |
| `attempt` | |
| `acquired_at`, `heartbeat_at`, `expires_at` | |
| `status` | `ACTIVE`, `RELEASED`, `EXPIRED`, `REVOKED` |

Rules:

- TTL 60s, heartbeat every 15s.
- Only the holder may mutate the trial.
- Every write includes the fence.
- Expiry returns the trial to `PENDING` and destroys the group.

### Checkpoint

| Field | Notes |
|---|---|
| `checkpoint_id` | `ckpt_…` |
| `trial_id`, `attempt` | |
| `env_digest`, `manifest_hash` | validity keys |
| `kind` | `TRIAL_BOUNDARY`, `MID_TRIAL` |
| `state` | phase, step index, transcript offset |
| `workspace` | kind, artifact sha, size |
| `harness_state` | kind, artifact sha |
| `resume_mode` | `none`, `checkpoint_only`, `full` |
| `created_at` | |

Rules:

- A checkpoint is valid only for the exact digest/hash.
- A repair produces a new digest; old checkpoints are rejected.
- Corrupt or incompatible checkpoints fail closed and are disclosed.
- `resume_mode: none` means restart source, not mid-trial resume.

### Action

| Field | Notes |
|---|---|
| `action_id` | `act_…` |
| `run_id`, `trial_id`, `task_id` | |
| `type` | see lattice |
| `actor` | system, rule, agent, human |
| `reason` | required |
| `payload` | typed |
| `status` | `PROPOSED`, `APPROVED`, `EXECUTING`, `SUCCEEDED`, `FAILED`, `REJECTED` |
| `result` | |
| `evidence_refs` | |
| `episode_id` | |
| `created_at` | |

Action lattice:

`NONE`, `RESTART_TRIAL`, `REBUILD_ENV`, `RAISE_TIMEOUT`, `REQUEUE`,
`QUARANTINE_TASK`, `ESCALATE`, `PAUSE`, `KILL`, `PROPOSE_RECIPE_PATCH`.

There is no verb for editing tasks, tests, verifiers, gold, or scores.

### Event

| Field | Notes |
|---|---|
| `seq` | monotonic per run |
| `ts` | |
| `event_id` | |
| `run_id`, `trial_id`, `node_id` | |
| `kind` | namespaced |
| `actor` | |
| `data` | small, no raw prompts |

Event namespaces:

`run.*`, `trial.*`, `attempt.*`, `sandbox.*`, `node.*`, `lease.*`,
`checkpoint.*`, `health.*`, `budget.*`, `verifier.*`, `evidence.*`, `action.*`,
`agent.*`, `onboarding.*`, `policy.*`.

Rules:

- Append-only; fsync on write.
- No secrets; no raw prompts (transcripts are artifacts).
- Current state is a projection of events.
- JSONL export remains portable.

### Artifact

| Field | Notes |
|---|---|
| `sha256` | identity |
| `name` | logical name |
| `size` | |
| `media_type` | |
| `created_at` | |

### EvidenceBundle

A portable directory:

```
manifest.json
events.jsonl
artifacts/<sha256>
verification.json
```

Manifest includes run config, artifact list, digest, schema version, and
recovery/audit projections.

### AgentRun / Proposal

See [04-agent-runtime.md](04-agent-runtime.md).

| Field | Notes |
|---|---|
| `agent_run_id` | `agent_…` |
| `spec_name`, `spec_version` | |
| `model` | |
| `status` | `RUNNING`, `SUCCEEDED`, `FAILED`, `BUDGET_EXHAUSTED`, `BLOCKED` |
| `steps` | tool calls |
| `tokens`, `cost_usd` | |
| `proposal_id` | |
| `trace_artifact` | |

`Proposal`: `proposal_id`, `kind`, `payload`, `confidence`, `evidence`,
`unresolved`, `idempotency_key`, `status`.

---

## 3. State machines

### Run

```
DRAFT → PLANNED → QUEUED → RUNNING → COMPLETED
                        │        ├→ PAUSED → RUNNING
                        │        ├→ CANCELLED
                        │        └→ FAILED
```

### Trial

```
PENDING → PROVISIONING → READY → RUNNING → COLLECTING → VERIFYING → VERDICT
   ↑            │            │         │            │            │
   └────── INFRA_FAILED ─────────────────────────────────────────┘
                              │
                              ▼
                         DEAD (excluded, with reason)
```

Rules:

- `VERDICT` and `DEAD` are terminal.
- `INFRA_FAILED` may return to `PENDING` for a bounded retry.
- A trial can move to `DEAD` with a reason from any non-terminal state.
- Illegal transitions raise and are never silently ignored.

### Attempt

```
PENDING → RUNNING → SUCCEEDED
              │
              ├→ FAILED
              └→ INTERRUPTED
```

### SandboxGroup

```
REQUESTED → RESERVED → CREATING → PROVISIONING → READY → RUNNING
                │                        │                   │
                └──────────────► FAILED ◄┘                   ▼
                                                         COLLECTING
                                                             │
                                                             ▼
                                                        DESTROYING → DESTROYED
```

### Lease

`ACTIVE → RELEASED | EXPIRED | REVOKED`

### Action

```
PROPOSED → APPROVED → EXECUTING → SUCCEEDED | FAILED
PROPOSED → REJECTED
```

### AgentRun

```
QUEUED → RUNNING → SUCCEEDED
              ├→ FAILED
              ├→ BUDGET_EXHAUSTED
              └→ BLOCKED
```

---

## 4. Invariants

1. **Kernel invariant:** no contract mutates task, test, verifier, or gold.
2. **Frozen references:** every run cites a frozen harness manifest hash and
   benchmark digest.
3. **One group per trial:** no pooling, no reuse across trials or verifier.
4. **One active lease per trial:** a second live group is a bug.
5. **Queue, don't exclude:** temporary capacity shortage leaves a trial
   `PENDING`; only impossible requirements are excluded.
6. **Secrets are references:** no contract, event, report, or bundle contains a
   key.
7. **Every intervention is an action; every action is an event.**
8. **Unknown fields are rejected** at versioned boundaries.
9. **Content addressing:** artifacts, checkpoints, manifests, recipes are
   identified by hash.
10. **The verifier does not know an action exists.** It grades artifacts.
11. **A terminal trial has evidence refs.**
12. **A model failure is only declared when the verdict is reproducible.**

---

## 5. Projections

| Projection | Built from | Used by |
|---|---|---|
| `run.status` | `run.*` events | UI, API |
| `trial.state` | `trial.state` events | UI, scheduler |
| `run.summary` | `trial.result` events | report, compare |
| `run.audit` | actions + trial events | report |
| `queue` | trials + leases | scheduler |
| `capacity` | leases + node heartbeats | autoscaler |
| `agent.trace` | agent events | UI, agent eval |
| `evidence.index` | artifacts + manifest | verify, UI |

Projections are rebuildable. Deleting a projection must not lose truth.

---

## 6. Schema evolution

- Additive fields bump `schema_version`.
- Unknown fields are rejected for v1 contracts.
- Old events remain readable; projection code handles old versions.
- A breaking change is a new entity/version, not an in-place mutation.
- Migrations are explicit and tested against a fixture database.

---

## 7. Implementation contract

- All IDs are generated through one helper.
- All hashes use the canonical JSON implementation.
- All state transitions go through a single validator.
- All persistence uses the repository layer; no SQL in route handlers.
- All events are emitted through the event store, never directly to the UI.
- All contracts have `to_dict`/`from_dict` and round-trip tests.
- All timestamps are UTC epoch seconds.

---

## 8. Acceptance

- Every entity round-trips through JSON without loss.
- Every state machine has an illegal-transition test.
- Every invariant has at least one test.
- A run can be reconstructed entirely from its events.
- A bundle can be verified without the original database.
