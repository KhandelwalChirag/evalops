# 02 — Architecture

**Status:** baseline for v1
**Owner:** engineering
**Depends on:** [01-prd.md](01-prd.md), [15-decisions.md](15-decisions.md)

---

## 1. Shape

Benchy is a **local-first, modular monolith** with a clear split between the
product control plane and the measurement kernel.

```
┌──────────────────────────────────────────────────────────────────────────────┐
│                              BENCHY WEB                                     │
│  React + Vite SPA · SSE live stream · xterm.js · evidence viewer           │
└───────────────────────────────┬──────────────────────────────────────────────┘
                                │ REST + SSE
┌───────────────────────────────▼──────────────────────────────────────────────┐
│                          API / CONTROL PLANE                                │
│  FastAPI · projects · runs · plans · queue · leases · actions · events      │
└───────┬────────────────────┬────────────────────┬────────────────────────────┘
        │                    │                    │
┌───────▼─────────┐  ┌───────▼─────────┐  ┌───────▼────────────────────────────┐
│ AGENT RUNTIME   │  │ SCHEDULER       │  │ RUN GUARDIAN                       │
│ onboarding      │  │ placement       │  │ deterministic monitor              │
│ diagnosis       │  │ autoscaler      │  │ LLM diagnoser (proposal-only)      │
│ reporting       │  │ leases/drain    │  │ recovery executor (typed actions)  │
└───────┬─────────┘  └───────┬─────────┘  └───────┬────────────────────────────┘
        │                    │                    │
┌───────▼────────────────────▼────────────────────▼────────────────────────────┐
│                          EXECUTION PLANE                                    │
│ NodeManager · SandboxGroup · per-trial isolation · verifier isolation       │
│ Docker · SSH · Modal · Nebius · AWS · GCP · E2B                             │
└───────────────────────────────┬──────────────────────────────────────────────┘
                                │
┌───────────────────────────────▼──────────────────────────────────────────────┐
│                    MEASUREMENT KERNEL (evalops)                             │
│ task · recipe · trial · verifier · gateway · taxonomy · evidence · report   │
└───────────────────────────────┬──────────────────────────────────────────────┘
                                │
┌───────────────────────────────▼──────────────────────────────────────────────┐
│                            DATA PLANE                                       │
│ event store · artifact store · checkpoints · manifests · evidence bundles   │
│ SQLite + FS now → Postgres + S3 later                                       │
└──────────────────────────────────────────────────────────────────────────────┘
```

---

## 2. Planes and responsibilities

### 2.1 Web

- Onboarding and manifest review.
- Benchmark/model selection.
- Plan review.
- Live run console.
- Evidence, comparison, settings.

The web never talks to Docker, databases, or model providers directly. It only
uses the API.

### 2.2 Control plane

- Owns immutable `RunSpec`, `HarnessManifest`, `BenchmarkVersion`.
- Produces `RunPlan`.
- Owns queue, leases, actions, events, projections.
- Exposes REST + SSE.
- Enforces policy and budgets.
- Does not contain verifier logic.

### 2.3 Agent runtime

- Runs onboarding, diagnosis, and reporting agents.
- Enforces tool allowlists, budgets, sandboxes, and output schemas.
- Emits proposals, never direct measurement mutations.
- Traces every step.

### 2.4 Scheduler

- Places trials on nodes.
- Reserves capacity, creates sandbox groups, leases, heartbeats.
- Scales local/remote workers.
- Drains and garbage-collects.

### 2.5 Guardian

- Deterministic failure detection.
- Heuristic signals.
- Optional LLM diagnosis (proposal-only).
- Typed recovery execution.
- Checkpoint/resume orchestration.

### 2.6 Execution plane

- `NodeManager` and `SandboxGroup` implementations.
- Docker first; remote providers later.
- No benchmark semantics; no scoring.

### 2.7 Measurement kernel (evalops)

- Task/recipe/trial state machine.
- Verifier isolation.
- Failure taxonomy.
- Model gateway.
- Evidence, manifests, reports.

This is the part that must remain small, deterministic, and heavily tested.

### 2.8 Data plane

- Event store (SQLite now, Postgres later).
- Artifact store (filesystem now, S3 later).
- Checkpoints.
- Evidence bundles.
- Projections for UI.

---

## 3. Process model

### Local mode

Two processes, one machine:

```
benchy api      # FastAPI + static web + SSE
benchy worker   # queue consumer, scheduler, trial executor
```

They share:

- SQLite database
- artifact directory
- Docker daemon

A single `benchy up` can supervise both. For development, they can run in
separate terminals.

### Cloud mode

```
web (static/CDN)
  → api (N replicas)
      → Postgres
      → S3
      → queue (Postgres SKIP LOCKED; NATS later)
  → worker pool
      → node agents / provider APIs
      → sandboxes
```

No shared local filesystem. Workers use leases and fencing.

### Why not microservices now

The boundaries are already explicit (`engine`, `controlplane`, `agents`,
`providers`). Splitting into services adds network failure modes before there is
load to justify them. Keep a modular monolith until a boundary hurts.

---

## 4. Module map

```
apps/api                 FastAPI routes, SSE, auth, static web
apps/web                 React + Vite
packages/engine          evalops kernel: task, recipe, trial, verifier, gateway, evidence
packages/contracts       domain contracts and schema versions
packages/controlplane    runs, plans, queue, leases, actions, projections
packages/agents          AgentRuntime, AgentSpec, tools, proposals, gates
packages/onboarding      scanner, manifest runner, harness gates
packages/scheduler       placement, autoscaler, node manager
packages/providers       docker, ssh, modal, nebius, aws, gcp
packages/benchmarks      terminal-bench, swe-bench, custom suites
packages/guardian        monitor, diagnosis, recovery executor
packages/cli             benchy CLI
packages/sdk             Python client
ops/migrations           Alembic
ops/docker               local and cloud images
```

### Import rules

- `engine` must not import `controlplane`, `agents`, `web`, or `cli`.
- `controlplane` may import `engine` and `contracts`.
- `agents` may import `contracts`, but must not import `engine` internals.
- `providers` implement `engine`/`scheduler` contracts; they do not import
  `web`.
- `web` uses only the generated API client.
- `engine` must remain dependency-light and deterministic.

---

## 5. Technology choices

| Layer | Choice | Decision |
|---|---|---|
| Language | Python 3.12+ | [D1](15-decisions.md#d1-python-modular-monolith) |
| API | FastAPI + Pydantic v2 | D1 |
| DB | SQLAlchemy 2 + Alembic; SQLite → Postgres | D2 |
| Queue | DB-backed queue + leases | D3 |
| Agents | PydanticAI behind `AgentRuntime` | D4 |
| Web | React 19 + TypeScript + Vite | D5 |
| Realtime | SSE; WebSocket for terminal attach | D5 |
| Artifacts | Content-addressed local FS → S3 | D6 |
| Evidence | Hash-chained manifest + bundle | D6 |
| Observability | OpenTelemetry + structlog | D7 |
| Testing | pytest + testcontainers + Playwright | [13](13-testing-and-quality.md) |

---

## 6. Data flow of a run

1. User submits repo + benchmark + models.
2. Control plane creates a `RunSpec` draft.
3. Onboarding produces a frozen `HarnessManifest`.
4. Planner composes `EnvironmentRecipe`s and a `RunPlan`.
5. User approves; `RunSpec` freezes.
6. Queue emits `Trial` jobs.
7. Scheduler reserves a node and creates a `SandboxGroup`.
8. Worker acquires a `Lease` and executes the trial.
9. Gateway records model calls.
10. Verifier runs in a separate sandbox.
11. Evidence artifacts are written and hashed.
12. Events are appended; UI streams projections.
13. Guardian evaluates signals and may emit actions.
14. Run finalizes: report, bundle, verification.

---

## 7. Deployment topologies

### T0 — Developer laptop

- SQLite
- local FS
- Docker
- one API + one worker
- web at `localhost`

### T1 — Single cloud VM

- SQLite or Postgres
- local FS or S3
- Docker
- one API + one worker
- optional reverse proxy

### T2 — Cloud with remote workers

- Postgres
- S3
- API replicas
- worker pool
- node agents on provider VMs
- one remote provider

### T3 — Multi-tenant

- Postgres with row-level tenancy or schema-per-tenant
- S3 prefix per tenant
- auth, roles, quotas
- per-tenant keys
- audit export

Do not build T3 before T2 is boring.

---

## 8. Failure domains

| Domain | Failure | Blast radius | Recovery |
|---|---|---|---|
| Web | tab closes | none | state in DB |
| API | process dies | reads fail | restart; worker continues |
| Worker | process dies | in-flight trial | lease expiry → requeue |
| Node | machine dies | its trials | lease expiry → requeue |
| Sandbox | container dies | one trial | retry with checkpoint |
| Gateway | process dies | one trial | restart/retry |
| DB | disk full | control plane | fail closed; alert |
| Artifact store | write fails | one trial | mark infra failed; retry |
| Provider | API outage | placements | backoff/requeue |
| Model | 429/5xx | one trial | backoff/rotate/retry |

---

## 9. Extensibility points

- **Execution provider:** implement `NodeDriver` + `SandboxGroup`.
- **Model provider:** implement `ModelProvider` (catalog, chat, pricing).
- **Benchmark family:** implement `BenchmarkLoader` + verifier adapter.
- **Harness:** add a `HarnessManifest` or a built-in adapter.
- **Agent:** add an `AgentSpec` and tools.
- **Artifact store:** implement the content store interface.
- **Auth:** local none → GitHub OAuth → org SSO.

---

## 10. What not to build

- A custom sandbox runtime.
- A model inference server.
- A general-purpose observability backend.
- A public leaderboard.
- A workflow engine (Temporal) before the DB queue is insufficient.
- Kubernetes before a single VM is insufficient.
- A free-roaming agent with shell access to the control plane.

---

## 11. Implementation contract

Core development must satisfy:

1. `engine` has no imports from `controlplane`, `agents`, `web`, or `cli`.
2. Every persisted entity has a schema version.
3. Every state transition is validated.
4. Every side effect emits an event or an action.
5. The API has an OpenAPI schema and a generated TypeScript client.
6. Local mode runs with one command and no external services beyond Docker.
7. Cloud mode changes adapters, not domain logic.
8. Contract tests gate the build.

---

## 12. Acceptance

- A new engineer can run `benchy up`, connect a repo, and execute the MVP
  scenario from [16-mvp-acceptance.md](16-mvp-acceptance.md).
- Killing the API or worker does not lose completed trials.
- No module imports another module's internals outside the allowed boundaries.
- The same domain code runs against SQLite and Postgres.
