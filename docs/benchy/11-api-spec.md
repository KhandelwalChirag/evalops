# 11 — API specification

**Status:** baseline for v1
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md), [10-observability-and-evidence.md](10-observability-and-evidence.md)

The API is the only interface between the web app and the control plane. The
CLI and SDK use the same API.

---

## 1. Conventions

| Rule | Detail |
|---|---|
| Base path | `/api/v1` |
| Format | JSON, UTF-8 |
| IDs | prefixed opaque strings |
| Time | UTC epoch seconds (float) |
| Pagination | `limit`, `cursor`; response `next_cursor` |
| Idempotency | `Idempotency-Key` on create/action endpoints |
| Errors | RFC 7807-style `application/problem+json` |
| Versioning | path version; additive fields only within v1 |
| Auth | local: none; cloud: session cookie + CSRF, or bearer for CLI |
| SSE | `text/event-stream` |

### Error shape

```json
{
  "type": "https://benchy.dev/errors/validation",
  "title": "Validation failed",
  "status": 422,
  "detail": "harness_manifest_id must reference a frozen manifest",
  "instance": "/api/v1/runs",
  "code": "MANIFEST_NOT_FROZEN",
  "fields": { "harness_manifest_id": "not frozen" }
}
```

### Common headers

- `X-Request-Id`
- `Idempotency-Key`
- `X-Benchy-Project` (local default; cloud from auth)

---

## 2. Resources

```
/api/v1/projects
/api/v1/sources
/api/v1/harnesses
/api/v1/harnesses/{id}/gates
/api/v1/benchmarks
/api/v1/benchmarks/{id}/versions
/api/v1/models
/api/v1/endpoints
/api/v1/runs
/api/v1/runs/{id}/plan
/api/v1/runs/{id}/trials
/api/v1/runs/{id}/events
/api/v1/runs/{id}/stream
/api/v1/runs/{id}/actions
/api/v1/runs/{id}/evidence
/api/v1/runs/{id}/report
/api/v1/runs/{id}/verify
/api/v1/agents/runs
/api/v1/agents/proposals
/api/v1/setup/options
/api/v1/setup/sessions
/api/v1/setup/sessions/{id}
/api/v1/setup/sessions/{id}:start
/api/v1/health
/api/v1/system/health
/api/v1/system/issues
/api/v1/system/capacity
/api/v1/system/capacity:apply
```

The guided setup endpoints are specified in
[setup-api.md](setup-api.md). They compose sources, onboarding, benchmarks,
models, and runs; the existing resource semantics below still apply.

The `/api/v1/system/*` contract is documented in
[system-health-api.md](system-health-api.md). That document also defines the
`build` identity block returned by `GET /api/v1/health`.

---

## 3. Projects

### `GET /projects`

```json
{
  "items": [
    { "project_id": "proj_...", "name": "default", "created_at": 0.0 }
  ],
  "next_cursor": null
}
```

### `POST /projects`

```json
{ "name": "agent-team" }
```

Local mode creates a default project automatically.

---

## 4. Sources and harnesses

### `POST /sources`

```json
{
  "project_id": "proj_...",
  "repo_url": "https://github.com/org/repo",
  "commit": "40-hex-or-branch",
  "subdir": "."
}
```

Response: `source_id`, resolved `commit`, `tree_hash`, `license`.

### `POST /harnesses:scan`

Kicks off onboarding.

```json
{
  "source_id": "src_...",
  "benchmark_family": "terminal-bench",
  "hints": { "entrypoint": "aider" }
}
```

Response: `agent_run_id`, `status: queued`.

### `GET /harnesses/{id}`

Returns the manifest draft/frozen record, gate report, confidence, unresolved
questions, and evidence refs.

### `POST /harnesses/{id}:freeze`

Requires all required gates to pass.

### `POST /harnesses/{id}:retry-gates`

Re-runs gates after a manual edit. Idempotency key required.

---

## 5. Benchmarks

### `GET /benchmarks`

List catalog entries with version, license, task count, verifier mode.

### `GET /benchmarks/{id}/versions/{version}`

Returns task ids, digest, requirements, provenance.

### `POST /benchmarks:register`

Admin/CLI operation for a custom suite.

```json
{
  "name": "private-suite",
  "source": "local:/path/to/suite",
  "license": "internal",
  "verifier_mode": "patch"
}
```

---

## 6. Models and endpoints

### `POST /endpoints`

```json
{
  "provider": "openrouter",
  "base_url": "https://openrouter.ai/api/v1",
  "api_key_ref": "secret://...",
  "label": "openrouter-main"
}
```

### `GET /models?provider=...`

Returns live catalog or cached catalog with capabilities and pricing source.

### `POST /models:probe`

Sends one tiny request per model; returns live status.

### `POST /models:test-connection`

Validates the provider/model/base URL shape and probes `GET /models` plus one
minimal chat completion. Returns a classified result (`unauthorized`,
`forbidden`, `not_found`, `timeout`, `unreachable`, `model_not_listed`, ...)
with actionable copy. A pasted `api_key` is used in memory only and is never
returned. `/setup/provider:test-connection` is the guided-setup alias.

### `POST /endpoints/{endpoint_id}:rotate-key` · `GET|DELETE /endpoints/{id}/key`

Rotate/replace a key (`api_key`, `api_key_env`, or `api_key_ref`), read safe key
metadata, or delete the reference. A pasted value is stored atomically as a
`0600` secret file and never echoed; mutations are audited under
`BENCHY_HOME/audit/keys.jsonl`.

---

## 7. Runs

### `POST /runs`

Create a draft run spec.

```json
{
  "project_id": "proj_...",
  "harness_manifest_id": "harn_...",
  "benchmark_version_id": "bmkv_...",
  "arms": [
    { "benchmark_version_id": "bmkv_...", "model_ids": ["model-a"] }
  ],
  "task_ids": ["task-1", "task-2"],
  "trials_per_task": 1,
  "budget": {
    "max_usd": 5.0,
    "max_prompt_tokens": 2000000,
    "max_completion_tokens": 200000,
    "max_wall_clock_s": 3600
  },
  "concurrency": { "max_trials": 4 },
  "retries": { "max_infra": 2, "max_verifier": 1 },
  "verification": { "repeats": 2 }
}
```

Response: `run_id`, `spec_hash`, `status: DRAFT`.

### `POST /runs/{id}:plan`

Returns a `RunPlan`:

```json
{
  "run_id": "run_...",
  "resolved_tasks": 2,
  "arms": 1,
  "trials": 2,
  "estimated_cost_usd": 1.42,
  "estimated_wall_clock_s": 900,
  "node_requirements": { "cpus": 4, "memory_mb": 8192, "containers": 2 },
  "warnings": ["model price unknown; token cap will enforce budget"],
  "budget_ok": true
}
```

### `POST /runs/{id}:start`

Freezes the spec and queues it. Requires `budget_ok` and a frozen manifest.

### `POST /runs/{id}:pause`
### `POST /runs/{id}:resume`
### `POST /runs/{id}:cancel`
### `POST /runs/{id}:retry-trial`

Actions require `Idempotency-Key` and a reason.

### `GET /runs`

Filters: status, project, harness, benchmark, model, date.

### `GET /runs/{id}`

Returns run, spec, plan, summary, recovery, audit, cost.

### `GET /runs/{id}/trials`

Paginated trial list with state, verdict, failure class, cost, evidence refs.

### `GET /runs/{id}/events`

Paginated event log. `after_seq`, `kind`, `trial_id` filters. By default `limit`
windows forward from the cursor (oldest first); `tail=1` returns the newest
`limit` events instead — still oldest first — for callers that need the current
event rather than the beginning of the run.

### `GET /runs/{id}/stream`

SSE. See §8.

### `GET /runs/{id}/report?format=md|json|html`

### `GET /runs/{id}/evidence`

Artifact index.

### `GET /runs/{id}/evidence/{sha}`

Download artifact; `Content-Type` from media type.

### `POST /runs/{id}:verify`

Recompute bundle hashes and verifier repeats.

---

## 8. SSE

```
GET /api/v1/runs/{id}/stream
Accept: text/event-stream
Last-Event-ID: 142
```

Event shape:

```
id: 143
event: trial.state
data: {"seq":143,"ts":...,"run_id":"run_...","trial_id":"trial_...","kind":"trial.state","data":{"from":"RUNNING","to":"COLLECTING"}}
```

Event types:

- `trial.state`
- `trial.result`
- `sandbox.log`
- `gateway.call`
- `verifier.result`
- `action`
- `budget`
- `agent.step`
- `run.finished`

Rules:

- One stream per run; reconnect with `Last-Event-ID`.
- Heartbeat every 15s.
- High-volume logs are coalesced.
- Authorization is checked before streaming.
- No secrets in events.

---

## 9. Agents

### `GET /agents/runs/{id}`

Trace, steps, tokens, cost, status, proposal.

### `GET /agents/proposals/{id}`

Proposal payload, evidence, gate results, status.

### `POST /agents/proposals/{id}:approve|reject`

Human-gated proposals only.

---

## 10. Actions

### `POST /runs/{id}/actions`

```json
{
  "type": "RETRY_TRIAL",
  "trial_id": "trial_...",
  "reason": "transient gateway 502",
  "idempotency_key": "..."
}
```

Allowed for humans:

- `PAUSE`, `RESUME`, `CANCEL`
- `RETRY_TRIAL`, `QUARANTINE_TASK`
- `APPROVE_PROPOSAL`, `REJECT_PROPOSAL`

System actions use the same action ledger internally.

---

## 11. CLI mapping

| CLI | API |
|---|---|
| `benchy run start` | `POST /runs` + `:plan` + `:start` |
| `benchy run watch` | `GET /runs/{id}/stream` |
| `benchy run report` | `GET /runs/{id}/report` |
| `benchy verify` | local bundle verification |
| `benchy harness scan` | `POST /harnesses:scan` |
| `benchy models list` | `GET /models` |
| `benchy ci` | `POST /runs` + wait + exit code |

The CLI must support `--json` for machine use and a stable exit-code contract.

---

## 12. Auth and authorization

### v1 local

- No auth.
- Loopback only.
- One default project.

### v1.1 cloud

- GitHub OAuth session.
- Project membership.
- Roles: owner, admin, member, viewer.
- API tokens for CLI/CI (scoped, revocable).

### Rules

- A user can only read/write their projects.
- Artifacts are project-scoped.
- Admin actions are audited.
- SSE checks authorization.

---

## 13. Implementation contract

- FastAPI routers map 1:1 to resources.
- Pydantic schemas generate OpenAPI.
- The TypeScript client is generated, not hand-written.
- All mutating endpoints accept `Idempotency-Key`.
- All list endpoints are paginated.
- Errors use the problem+json shape.
- SSE is backed by the event store, not an in-memory bus.

---

## 14. Acceptance

- OpenAPI validates.
- Generated TS client compiles.
- Every mutating endpoint is idempotent.
- SSE reconnects without missing events.
- A run can be driven entirely from the CLI.
- The API never returns a secret.
