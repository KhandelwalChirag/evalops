# Guided setup API

**Status:** implemented (T2)
**Base path:** `/api/v1/setup`
**Consumers:** the setup wizard (T3), CLI/SDK integrations, and tests

This API composes the existing source resolver, onboarding/gates service,
benchmark catalog, model endpoints, and `RunService`. It does not duplicate
their logic. The wizard can be built entirely against this document.

---

## 1. Lifecycle

```
GET  /setup/options                    inspect what this machine can run
POST /setup/sessions                   persist a replayable setup session
GET  /setup/sessions                   list sessions (newest first)
GET  /setup/sessions/{session_id}      reload a session, progress, tasks, links
PATCH /setup/sessions/{session_id}      edit a draft/failed session in place
POST /setup/sessions/{session_id}:duplicate  copy saved inputs into a new draft
POST /setup/sessions/{session_id}:start  enqueue job -> worker resolves -> gates -> freeze -> plan -> queue
POST /setup/sessions/{session_id}:retry  retry a failed/cancelled session with saved inputs
POST /setup/sessions/{session_id}:cancel cancel a queued job or ask a running job to stop
GET  /setup/sessions/{session_id}/job    lightweight job/phase poll
GET  /setup/sessions/{session_id}/events durable audit trail for the session
DELETE /setup/sessions/{session_id}      delete a draft/failed session (idempotent)
POST /setup/provider:test-connection     validate provider/model/base URL + probe catalog/chat
POST /endpoints/{endpoint_id}:rotate-key replace or rotate a key reference
GET  /endpoints/{endpoint_id}/key        key presence/source metadata (never a value)
DELETE /endpoints/{endpoint_id}/key      delete the key reference and managed file
```

A session has these lifecycle states:

| `status` | Meaning |
|---|---|
| `draft` | Validated and stored; no run has been started. |
| `starting` | A durable setup job is queued or running in the worker. |
| `started` | A run id is linked. The run may still be queued/running/completed. |
| `failed` | Start failed before a run was created. `error`, `job.error`, and `gates` explain why. |
| `cancelled` | The setup job was cancelled before a run was created. Retry with saved inputs. |

`GET /setup/sessions/{id}` exposes both the durable job (`job`) and
`progress.phase`. While setup is running the phase comes from the job:
`resolving`, `cloning`, `gates`, `freeze`, `plan`, then `queued`. After a run
exists the phase follows the run: `run_created`, `run_planned`, `queued`,
`running`, `paused`, `completed`, `failed`, or `cancelled`.

### Legal lifecycle transitions

The API enforces the following state machine. Illegal calls return `409`
`CONFLICT` with a typed `fields.status` (or `fields.run_id` when a run exists).
The server also returns the same decision as `actions` on every session, so a
stale UI can disable a control with the server's reason.

| Operation | Allowed from | Result |
|---|---|---|
| `PATCH .../{id}` | `draft`, `failed` (no run, no active job) | Same session id, revalidated, `status=draft`, `error=null`; failure history stays on the job. |
| `POST ...:duplicate` | any session | New `draft` session with copied inputs; no jobs, run links, source/harness links, result/error, or plaintext secret. |
| `DELETE .../{id}` | `draft`, `failed` (no run, no active job) | Session and its jobs removed; repeat DELETE is `200` with `already_deleted=true`. |
| `POST ...:start` | `draft`, `failed`, `cancelled` | Enqueue one job; `starting`. Replays are idempotent while active or after a run. |
| `POST ...:retry` | `failed`, `cancelled` | New job using saved inputs; `starting`. Replays while active or after a run are idempotent. |
| `POST ...:cancel` | `starting` with a queued/running job | Immediate `cancelled` for queued, cooperative `cancel_requested` for running. |

A `started` session (a run exists) is never destructively edited, deleted, or
cancelled through the setup API; use the run API instead. A `cancelled` session
is retained as history and can only be retried or duplicated. `starting`
sessions can only be cancelled (or replayed with `:start`/`:retry`).

Every mutation appends a durable audit event with an actor under the session's
event stream (`setup.session.created`, `edited`, `duplicated`, `started`,
`retried`, `cancelled`, `cancel_requested`, `completed`, `failed`, `deleted`).
Read it with `GET /setup/sessions/{id}/events`. Worker transitions use
`actor.type=system` with the worker holder id; user calls use `actor.type=user`
and the supplied `actor` (default `local`).

### Asynchronous start

`POST ...:start` validates the session, inserts one durable `queued` setup job,
and returns `202` immediately. The worker claims the job with a lease and runs
the onboarding/planning work. A setup taking longer than five minutes never
holds the HTTP request open, so no client timeout applies. Progress is read by
polling `GET /setup/sessions/{id}` or `GET /setup/sessions/{id}/job`; the phase
history (`job.phases[]`) is durable and survives an API restart.

Job status values are `queued`, `running`, `succeeded`, `failed`, and
`cancelled`. A worker restart requeues a job whose lease expired (up to
`max_attempts`), and records `SETUP_JOB_LOST` with the attempt count when the
retry budget is exhausted. `cancel_requested` is visible while a running job
finishes its current blocking call; the job stops at the next phase boundary.

---

## 2. Secrets and idempotency

### API keys

A session may name a key in one of two ways:

| Input | Behaviour |
|---|---|
| `api_key_env` | Preferred. The value is resolved from the server environment at use time. Nothing is written to disk. |
| `api_key` | Written to a local secret file under `$BENCHY_HOME/secrets/setup/<session_id>.key` with mode `0600` (parent directory `0700`). The stored reference is `secret-file://secrets/setup/<session_id>.key`. |
| both | `api_key_env` wins. The inline `api_key` is ignored and not stored. A warning is returned. |

Session responses expose only booleans and safe labels:

- `model.key_present` — a value can currently be resolved.
- `model.api_key_env` — the environment variable name, if one was supplied.
- provider-level `api_key_present` / `provider_keys` — booleans only.

The raw secret is never written to the session record, returned by any setup
endpoint, included in list responses, or logged by the API. The internal
`api_key_ref` is not part of the public session shape. (Existing run responses
may include a non-secret reference such as `env://OPENROUTER_API_KEY` or
`secret-file://...`; the value is still never returned.)

`GET /setup/options` reports `key_present` from the actual secret source, not
merely from the existence of a reference. An endpoint whose env var is unset is
honestly reported as `false`. It also reports `key_source` (`env`,
`secret-file`, `keyring`, `none`, or `fixture`) and `key_required`; the same
fields are present on `/endpoints`.

### Test connection and key lifecycle (OSS-016)

`POST /setup/provider:test-connection` (alias: `POST /models:test-connection`)
validates the request shape first, then probes `GET /models` and one minimal
`POST /chat/completions`. It reuses the OSS-015 preflight transport, but does
not measure latency and does not persist metadata. A transient provider/base
URL works, so the button is useful before a session exists.

```json
{
  "provider": "openrouter",
  "model_id": "vendor/model",
  "base_url": "https://openrouter.ai/api/v1",
  "api_key": "…",
  "api_key_env": "",
  "timeout_s": 10
}
```

Supply at most one of `api_key` (value for this probe only), `api_key_env`
(preferred; the API resolves it), or `endpoint_id` + `model_id` (existing
endpoint and its stored reference). `api_key_env` wins if both a value and a
name are supplied; the response says so. A pasted key is never persisted by the
test path.

The response is always `200` for a completed probe, with a stable
`failure_class` and actionable copy:

```json
{
  "ok": false,
  "verdict": "fail",
  "status": "unauthorized",
  "failure_class": "unauthorized",
  "title": "The provider rejected this key (HTTP 401)",
  "detail": "provider /models refused entitlement …",
  "action": "Check that the key belongs to openrouter and has not been revoked…",
  "retryable": false,
  "http_status": 401,
  "key": {
    "source": "pasted",
    "present": true,
    "env": "",
    "ref": "",
    "stored": false,
    "managed": false
  },
  "disabled_reasons": [],
  "warnings": [],
  "checks": [{"name": "catalog", "status": "fail", "http_status": 401}]
}
```

Failure classes: `unauthorized` (401), `forbidden` (403), `not_found` (404),
`timeout`, `unreachable`, `rate_limited` (429), `provider_error` (5xx),
`invalid_response`, `model_not_listed`, `missing_key`, and `config_error`
(shape/combination errors; no network call). The UI disables the button only
when there is no provider/model/base URL to test and renders
`disabled_reasons` instead of guessing.

Key lifecycle:

| Call | Behaviour |
|---|---|
| `POST /endpoints/{id}:rotate-key` with `api_key` | Validates the value, writes `$BENCHY_HOME/secrets/endpoints/<id>.key` atomically with mode `0600`, stores `secret-file://…`. |
| `POST /endpoints/{id}:rotate-key` with `api_key_env` / `api_key_ref` | Stores the reference; an unset env var is reported honestly as `key_present: false` with a warning. |
| `GET /endpoints/{id}/key` | `key_present`, `key_source`, `api_key_ref`, `managed`, `can_rotate`, `can_delete`; never a value. |
| `DELETE /endpoints/{id}/key` | Clears the reference, removes the managed `0600` file, and leaves an external env/secret source in place. Repeat calls return `already_absent: true`. |

All three mutations honour `Idempotency-Key`; repeating the same rotation
returns `changed: false`. Every mutation appends a value-free line to
`$BENCHY_HOME/audit/keys.jsonl` (action, endpoint, key source, changed,
reason). The value is never written to SQLite, a response, a log, or the audit
file.

### Idempotency

- `POST /setup/sessions` honours `Idempotency-Key`. Repeating the same body with
  the same key returns the original response (including the original
  `session_id`).
- `POST /setup/sessions/{id}:start` honours `Idempotency-Key` and is also
  idempotent without it: a session can have at most one active setup job and
  link at most one run. The internal run idempotency key is `setup:<session_id>`.
- Replaying a start while the job is queued/running returns `202` with the same
  `job_id`; replaying after success returns the same `run_id`. It never creates
  a second job or run.
- A failed or cancelled start (no run created) may be retried with
  `POST ...:retry` (or `:start`) using the session's saved inputs. A failed gate
  report is re-run unless the harness is already gated/frozen.

Errors use the existing RFC 7807-style problem response:

```json
{
  "type": "https://benchy.dev/errors/validation",
  "title": "Validation failed",
  "status": 422,
  "detail": "tasks are not part of the selected benchmark versions: nope",
  "instance": "/api/v1/setup/sessions",
  "code": "VALIDATION_FAILED",
  "fields": { "task_ids": "unknown: nope" }
}
```

---

## 3. `GET /api/v1/setup/options`

Query: optional `project_id` (defaults to the local project).

Returns everything the first wizard steps need. No network probe of model
providers is performed.

```json
{
  "schema_version": 1,
  "generated_at": 1760000000.0,
  "project_id": "proj_...",
  "assistant_harnesses": [
    {
      "id": "claude-code",
      "label": "Claude Code",
      "installed": false,
      "executable": "claude",
      "path": null,
      "builtin": false,
      "selection_hint": "Install Claude Code and put `claude` on PATH.",
      "available": false,
      "status": "unavailable",
      "unavailable_reason": "Claude Code CLI is not installed on the API host ('claude')",
      "fallback": "deterministic scanner",
      "fallback_note": "Benchy records the selection and uses the deterministic scanner. No assistant command runs and no capabilities are claimed."
    },
    {
      "id": "builtin",
      "label": "Benchy built-in harness",
      "installed": true,
      "executable": "benchy",
      "path": null,
      "builtin": true,
      "selection_hint": "Use the harness discovered by onboarding...",
      "available": true,
      "status": "builtin",
      "unavailable_reason": "",
      "fallback": "repository harness",
      "fallback_note": "No host CLI is required; onboarding discovers and installs the repository harness inside the sandbox."
    }
  ],
  "providers": [
    {
      "id": "nvidia-nim",
      "label": "NVIDIA NIM",
      "base_url": "https://integrate.api.nvidia.com/v1",
      "api_key_env": "NVIDIA_NIM_API_KEY",
      "api_key_present": false,
      "key_present": false,
      "configured": false,
      "model_count": 0,
      "models": [],
      "selection_hint": "OpenAI-compatible NVIDIA NIM endpoint."
    }
  ],
  "provider_keys": {
    "nvidia-nim": false,
    "openrouter": false,
    "openai-compatible": false,
    "benchy-fake": false
  },
  "models": [],
  "endpoints": [],
  "benchmark_versions": [],
  "capacity": {
    "cpus": 7.0,
    "memory_mb": 13000,
    "max_containers": 8,
    "docker_reachable": true,
    "docker_available": true,
    "docker_cli_present": true,
    "runtime": "docker",
    "isolated": true,
    "suggested_concurrency": 4,
    "suggested_concurrency_reason": "min(available containers, usable CPUs, max_workers); ..."
  }
}
```

### 3.1 `assistant_harnesses[]`

Always contains `claude-code`, `codex`, `opencode`, and the `builtin` fallback.

| Field | Type | Notes |
|---|---|---|
| `id` | string | `claude-code`, `codex`, `opencode`, or `builtin`. |
| `label` | string | UI label. |
| `installed` | boolean | `shutil.which` found one of the CLI names on the API host. `builtin` is always `true`. |
| `available` | boolean | Safe UX signal. Same as `installed` for CLIs; `true` for `builtin`. |
| `status` | string | `available`, `unavailable`, `builtin`, or `unknown`. |
| `unavailable_reason` | string | Empty when available; otherwise the honest install/fallback reason. |
| `fallback` | string | `deterministic scanner` for an unavailable CLI; `repository harness` for builtin. |
| `fallback_note` | string | UI copy explaining that no assistant command runs and no capability is claimed. |
| `executable` | string | Primary executable name (`claude`, `codex`, `opencode`, `benchy`). |
| `path` | string/null | Resolved executable path, or `null` when absent. |
| `builtin` | boolean | True only for `builtin`. |
| `selection_hint` | string | Honest next action for a missing CLI. |

`installed` is host detection, not a promise that a repository harness can run.
Onboarding still installs the repository's discovered harness inside the
sandbox. The wizard may render missing CLIs as unavailable but the API accepts
the selection and records it. When an unavailable CLI is selected, onboarding
records the selection and uses the deterministic scanner; it never claims the
CLI ran. `assistant_availability` on the session carries the same safe state.

### 3.2 `providers[]` and `provider_keys`

`providers` always includes at least `nvidia-nim`, `openrouter`, and
`openai-compatible`; `benchy-fake` and any provider already configured through
an endpoint are added. `provider_keys` is the same key-presence map as
`providers[].api_key_present`.

| Field | Type | Notes |
|---|---|---|
| `id` | string | Stable provider id. |
| `label` | string | UI label. |
| `base_url` | string | Preset base URL (empty for `openai-compatible`). |
| `api_key_env` | string | Conventional env var (`NVIDIA_NIM_API_KEY`, `OPENROUTER_API_KEY`, `OPENAI_API_KEY`, or empty). |
| `api_key_present` | boolean | True when the env var or any configured endpoint for this provider resolves a non-empty value. |
| `key_present` | boolean | Alias of `api_key_present` for consistency with model objects. |
| `configured` | boolean | At least one model is configured for this provider. |
| `model_count` | integer | Number of configured models. |
| `models` | array | Same objects as the top-level `models` array, filtered by provider. |
| `selection_hint` | string | Safe description. |

### 3.3 `models[]` and `endpoints[]`

`models[]` is the flat model picker. `endpoints[]` is the endpoint inventory.
Neither contains a secret value or an internal `api_key_ref`.

Model object:

| Field | Type |
|---|---|
| `ref` | string — stable `endpoint_id::model_id`, use as `model_ref` |
| `endpoint_id` | string |
| `provider` | string |
| `label` | string — endpoint label |
| `base_url` | string |
| `model_id` | string |
| `model_label` | string |
| `context_length` | integer |
| `tools` | boolean |
| `reasoning` | boolean |
| `tags` | string[] |
| `pricing` | object (`known`, `source`, `input_per_1m`, `output_per_1m`, …) |
| `price_known` | boolean |
| `pricing_source` | string |
| `key_present` | boolean |

Endpoint object:

| Field | Type |
|---|---|
| `endpoint_id` | string |
| `provider` | string |
| `label` | string |
| `base_url` | string |
| `key_present` | boolean |
| `api_key_env` | string — env var name for `env://` refs, else `""` |
| `models` | array of `{model_id, label, context_length, tools, reasoning, tags, pricing}` |

### 3.4 `benchmark_versions[]`

All versions visible to the project: project-owned suites plus `benchy://`
built-ins.

| Field | Type | Notes |
|---|---|---|
| `benchmark_version_id` | string | Use in `benchmark_version_ids`. |
| `benchmark_id` | string | Stable benchmark id. |
| `benchmark_name` | string | Display name. |
| `version` | string | Human version. |
| `digest` | string | Frozen content digest. |
| `verifier_mode` | string | `artifact` or `patch`. |
| `task_count` | integer | Number of tasks. |
| `health` | string | `healthy`, `broken`, or `unknown`. |
| `task_ids` | string[] | Stable task ids. |
| `tasks` | array | `{task_id, verifier_mode, health}` per task. |
| `license` | string | Provenance license or empty. |
| `source` | string | e.g. `benchy://fixtures/terminal-bench-lite`. |
| `requirements` | object | Suite-level resource hints. |

### 3.5 `capacity`

| Field | Type | Notes |
|---|---|---|
| `cpus` | number | Usable CPUs (one reserved for the API/worker). |
| `memory_mb` | integer | Usable memory (85% of host). |
| `max_containers` | integer | Planner ceiling. |
| `docker_reachable` | boolean | `docker version` succeeded against a daemon. |
| `docker_available` | boolean | Alias of `docker_reachable`. |
| `docker_cli_present` | boolean | `docker` exists on PATH. |
| `runtime` | string | Effective driver: `docker` or `process`. |
| `isolated` | boolean | True when the effective driver is Docker. |
| `suggested_concurrency` | integer | `GET /system/capacity` recommendation, at least 1 (falls back to the conservative default when capacity recommends 0). |
| `suggested_concurrency_reason` | string | Safe explanation for the UI. |
| `recommendation` | object | Full `/system/capacity` recommendation (`concurrency`, `reason`, `capped_by`, `slots`, …). |
| `concurrency` | object | Resolution for a new run: `concurrency`, `source`/`provenance`, `reason`, `recommended`, `blocked`. |

### Auto-concurrency provenance

`concurrency.source` (alias `provenance`) is one of:

| Value | Meaning |
|---|---|
| `recommended` | the user left concurrency blank and the capacity recommendation is used |
| `explicit` | the user set a value; it always wins and is never rewritten |
| `default` | no recommendation fits (for example Docker is required but down); a disclosed conservative fallback |

`blocked` is `true` when the recommendation was zero and the default was used.
The reason always names the limiting resource (`cpu`, `memory`, `containers`,
`safe_cap`, `requested`, `insufficient_resources`, or `docker`).

---

## 4. `POST /api/v1/setup/sessions`

Creates and validates a setup session. Returns `201` with the **session
resource** (section 6). Unknown fields are rejected.

### 4.1 Request body

| Field | Type | Required | Default | Validation |
|---|---|---|---|---|
| `project_id` | string/null | no | local project | Must exist. |
| `repo_url` | string | yes | — | `fixture://name`, `https://...`, `file://...`, or an absolute/relative local path. `http://` and `git@` are rejected. Local paths must exist. |
| `commit` | string | no | `""` | 40-hex or branch/ref; resolved at start by onboarding. |
| `subdir` | string | no | `"."` | Relative, no `..`, no absolute path. |
| `benchmark_version_ids` | string[] | yes | — | At least 1, known, project-scoped/built-in, duplicates collapsed. |
| `scope` | `"full"` \| `"subset"` | no | `"full"` | `full` selects every task; `subset` requires `task_ids`. |
| `task_ids` | string[] | subset only | `[]` | Must be empty for `full`; for `subset`, every id must exist in at least one selected version. |
| `model_ref` | string | yes | — | An existing `endpoint_id::model_id`, model id, or a raw model id when `provider`/`base_url` is supplied. |
| `provider` | string | no | existing/`openai-compatible` | Must be a preset or an already-configured provider. |
| `base_url` | string | required for new endpoints unless preset | `""` | `http://`, `https://`, or `fake://`. Presets fill NVIDIA/OpenRouter. |
| `api_key` | string | no | `""` | Stored as a `0600` file; never returned. |
| `api_key_env` | string | no | `""` | Env-var name matching `[A-Za-z_][A-Za-z0-9_]*`; wins over `api_key`. |
| `assistant_harness` | `"claude-code"` \| `"codex"` \| `"opencode"` \| `"builtin"` | no | `"builtin"` | Exact ids from options. |
| `benchmark_family` | string | no | `"terminal-bench"` | Passed to onboarding as a hint. |
| `trials_per_task` | integer | no | `1` | `1..50`. |
| `verification_repeats` | integer | no | `2` | `1..10`. |
| `max_usd` | number/null | no | `5.0` | `> 0` when supplied. |
| `max_wall_clock_s` | integer/null | no | `3600` | `1..604800` when supplied. |
| `concurrency` | integer/null | no | `null` (auto) | `1..64`; omitted/null uses the `/system/capacity` recommendation. An explicit value always wins. |
| `auto_start` | boolean | no | `false` | When true, create and enqueue the durable setup job; response is the `starting` session + job (poll it). |

Model resolution rules:

1. With no `provider`, `base_url`, `api_key`, or `api_key_env`, `model_ref`
   must resolve to an existing endpoint model. A bare `fixture-model` works for
   the built-in fixture endpoint.
2. With any override, the API creates a session-scoped endpoint using the
   supplied provider/base URL/key and the model id from `model_ref`.
3. `benchy-fake` defaults to `fake://benchy`.
4. A price is copied from an existing model only when the provider is
   unchanged; otherwise the model is marked `price_known: false` and the UI
   receives a warning. Unknown price is never reported as `$0.00`.

Full-benchmark example:

```json
{
  "repo_url": "fixture://demo-harness",
  "benchmark_version_ids": ["bmkv_tb_lite_200"],
  "scope": "full",
  "model_ref": "fixture-model",
  "assistant_harness": "builtin",
  "trials_per_task": 1,
  "verification_repeats": 2,
  "max_usd": 5.0,
  "max_wall_clock_s": 600
}
```

Subset + provider example:

```json
{
  "repo_url": "https://github.com/org/harness",
  "commit": "main",
  "subdir": ".",
  "benchmark_version_ids": ["bmkv_tb_lite_200", "bmkv_swe_lite_100"],
  "scope": "subset",
  "task_ids": ["write-greeting", "repair-config"],
  "model_ref": "meta/llama-3.3-70b-instruct",
  "provider": "nvidia-nim",
  "api_key": "nvapi-...",
  "assistant_harness": "opencode",
  "trials_per_task": 2,
  "verification_repeats": 3,
  "max_usd": 20,
  "max_wall_clock_s": 3600,
  "auto_start": false
}
```

Common `422` fields:

| Situation | `fields` key |
|---|---|
| Empty/unknown version list | `benchmark_version_ids` |
| `subset` without tasks, unknown task, or tasks with `full` | `task_ids` |
| `model_ref` cannot be resolved without overrides | `model_ref` |
| Unknown provider / missing base URL / bad scheme | `provider` or `base_url` |
| Malformed env name | `api_key_env` |
| `concurrency` outside `1..64` | `concurrency` |
| Bad URL/subdir/scope/assistant | `repo_url`, `subdir`, `scope`, `assistant_harness` |

---

## 5. `GET /api/v1/setup/sessions/{session_id}`

Returns the session resource. `404` if the id is unknown.

---

## 5a. `PATCH /api/v1/setup/sessions/{session_id}`

Changes a **draft** session's concurrency at review time.

```json
{ "concurrency": 4 }
```

or, to use the current recommendation:

```json
{ "use_recommendation": true }
```

Response is the updated session resource. Rules:

- an explicit `concurrency` becomes `source: "explicit"` and is never rewritten;
- `use_recommendation` re-reads `/system/capacity` (`recommended`, or `default`
  when no slot fits);
- once the session has a run (planned/queued/running) the request returns `409`
  `CONFLICT` and the run spec and plan are unchanged;
- the worker setting (`max_workers`) is never touched.

---

## 6. Session resource

Every create/start/get returns this shape. Fields are additive within v1.

```json
{
  "schema_version": 1,
  "session_id": "setup_...",
  "project_id": "proj_...",
  "status": "started",
  "created_at": 1760000000.0,
  "updated_at": 1760000100.0,
  "repo": {
    "repo_url": "fixture://demo-harness",
    "commit": "",
    "subdir": ".",
    "resolved_commit": "40-hex-or-empty",
    "source_id": "src_..."
  },
  "benchmark_version_ids": ["bmkv_tb_lite_200"],
  "benchmarks": [
    {
      "benchmark_version_id": "bmkv_tb_lite_200",
      "benchmark_id": "bmk_terminal_bench_lite",
      "benchmark_name": "terminal-bench-lite",
      "version": "2.0.0",
      "digest": "...",
      "verifier_mode": "artifact",
      "task_count": 2,
      "health": "healthy",
      "license": "MIT",
      "task_ids": ["add-two-numbers", "write-greeting"]
    }
  ],
  "scope": "full",
  "requested_task_ids": [],
  "selected_tasks": [
    {
      "task_id": "write-greeting",
      "benchmark_version_id": "bmkv_tb_lite_200",
      "benchmark_id": "bmk_terminal_bench_lite",
      "verifier_mode": "artifact",
      "health": "healthy"
    }
  ],
  "selected_task_ids": ["write-greeting"],
  "trials_per_task": 1,
  "verification_repeats": 2,
  "budget": { "max_usd": 5.0, "max_wall_clock_s": 600 },
  "concurrency": {
    "concurrency": 4,
    "max_trials": 4,
    "max_per_node": 4,
    "source": "recommended",
    "provenance": "recommended",
    "reason": "recommend 4 concurrent trial(s): 4 slot(s) by CPU ...",
    "recommended": 4,
    "recommendation_reason": "recommend 4 concurrent trial(s): ...",
    "capped_by": "cpu",
    "explicit": null,
    "requested": null,
    "default": 2,
    "blocked": false,
    "warnings": [],
    "resolved_at": 1760000000.0,
    "applied_to": "run.spec.concurrency",
    "worker_concurrency_changed": false,
    "immutable": false,
    "run_id": null
  },
  "model": {
    "model_ref": "fixture-model",
    "endpoint_id": "mep_...",
    "provider": "benchy-fake",
    "model_id": "fixture-model",
    "label": "Fixture model (deterministic)",
    "base_url": "fake://benchy",
    "price_known": true,
    "input_per_1m": 1.0,
    "output_per_1m": 2.0,
    "pricing_source": "manual",
    "api_key_env": "",
    "key_present": false
  },
  "assistant_harness": {
    "id": "builtin",
    "label": "Benchy built-in harness",
    "installed": true,
    "executable": "benchy",
    "path": null,
    "builtin": true,
    "selection_hint": "..."
  },
  "assistant_availability": {
    "id": "builtin",
    "label": "Benchy built-in harness",
    "available": true,
    "installed": true,
    "status": "builtin",
    "reason": "",
    "fallback": "repository harness",
    "fallback_note": "No host CLI is required; onboarding discovers and installs the repository harness inside the sandbox.",
    "executable": "benchy",
    "path": null,
    "builtin": true
  },
  "warnings": [],
  "progress": {
    "phase": "completed",
    "percent": 100,
    "message": "run completed",
    "run_status": "COMPLETED",
    "trials_total": 2,
    "trials_finished": 2,
    "trial_counts": { "VERDICT": 2 },
    "totals": {
      "trials": 2,
      "passed": 2,
      "failed": 0,
      "excluded": 0,
      "scored": 2,
      "cost_usd": 0.0004,
      "prompt_tokens": 1800,
      "completion_tokens": 600,
      "unknown_price_calls": 0
    }
  },
  "job": {
    "job_id": "setup_...",
    "status": "succeeded",
    "phase": "queued",
    "attempt": 1,
    "max_attempts": 2,
    "cancel_requested": false,
    "phases": []
  },
  "actions": {
    "edit": { "allowed": false, "reason": "setup already produced a run; create a new session to change inputs" },
    "duplicate": { "allowed": true, "reason": "" },
    "delete": { "allowed": false, "reason": "setup already produced a run; delete the run instead" },
    "retry": { "allowed": false, "reason": "retry is available only for a failed or cancelled start" },
    "start": { "allowed": false, "reason": "the session already has a run or an active setup job" },
    "cancel": { "allowed": false, "reason": "the setup already produced a run; cancel the run instead" }
  },
  "linked": {
    "source_id": "src_...",
    "harness_manifest_id": "harn_...",
    "agent_run_id": "agent_...",
    "run_id": "run_...",
    "dashboard_url": "/#/runs/run_..."
  },
  "run_id": "run_...",
  "dashboard_url": "/#/runs/run_...",
  "started": true,
  "source_id": "src_...",
  "harness_manifest_id": "harn_...",
  "agent_run_id": "agent_...",
  "source": { "source_id": "src_...", "repo_url": "...", "commit": "...", "subdir": ".", "license": "MIT", "tree_hash": "...", "local_path": "..." },
  "harness": {
    "manifest_id": "harn_...",
    "name": "demo-harness",
    "version": "1.0.0",
    "status": "frozen",
    "content_hash": "...",
    "engine": "process",
    "confidence": 0.98,
    "unresolved": []
  },
  "gates": {
    "verdict": "pass",
    "checks": [
      { "id": "clone", "required": true, "status": "pass", "detail": "...", "evidence": "sha256..." }
    ]
  },
  "run": { "run_id": "run_...", "status": "COMPLETED", "spec": {}, "plan": {}, "totals": {} },
  "error": null
}
```

Notes:

- `benchmarks` is the immutable snapshot selected at session creation.
- `selected_tasks` is the exact task set the run will use (one row per
  benchmark version/task pair; the same task id may appear under two versions).
- `selected_task_ids` is the de-duplicated flat id list for previews.
- `progress.percent` is trial completion for non-terminal runs and `100` once
  the run reaches `COMPLETED`, `FAILED`, or `CANCELLED`.
- `progress.totals` has a stable zero-filled shape before the run exists; after
  a run exists it mirrors the run totals.
- `run` is the same object as `GET /api/v1/runs/{id}` (abbreviated above) and is
  `null` before start. Use the run id for live SSE (`/api/v1/runs/{id}/stream`).
- `source`, `harness`, `gates`, and `run` are `null` until resolved.
- `actions` is the server's lifecycle decision for this exact state; the UI
  renders each control's `allowed` flag and shows `reason` when disabled. The
  API enforces the same rules, so a stale page cannot perform an illegal
  transition.
- On failure before a run, `status` is `failed`, `run_id` is `null`, `error`
  contains `{code,title,status,detail,fields,at}`, and the last gate report (if
  any) is still present in `gates`. Rejected/unsupported gate checks are also
  mirrored into the immediate problem response's `fields` (`gate:<id>` or
  `reason`).

---

## 7. `GET /api/v1/setup/sessions`

Query:

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `project_id` | string | local project | Project scope. |
| `limit` | integer | `50` | `1..200`. |
| `cursor` | string | — | `next_cursor` from the previous page. |

Response:

```json
{
  "items": [
    {
      "schema_version": 1,
      "session_id": "setup_...",
      "project_id": "proj_...",
      "status": "started",
      "created_at": 1760000000.0,
      "updated_at": 1760000100.0,
      "repo": { "repo_url": "...", "commit": "", "subdir": ".", "resolved_commit": "...", "source_id": "src_..." },
      "benchmark_version_ids": ["bmkv_..."],
      "scope": "full",
      "assistant_harness": { "id": "builtin", "installed": true, "...": "..." },
      "model": {
        "model_ref": "...",
        "endpoint_id": "mep_...",
        "provider": "benchy-fake",
        "model_id": "fixture-model",
        "base_url": "fake://benchy",
        "key_present": false
      },
      "trials_per_task": 1,
      "verification_repeats": 2,
      "run_id": "run_...",
      "dashboard_url": "/#/runs/run_...",
      "started": true,
      "source_id": "src_...",
      "harness_manifest_id": "harn_...",
      "agent_run_id": "agent_...",
      "progress": { "phase": "running", "percent": 50, "run_status": "RUNNING", "...": "..." },
      "linked": { "source_id": "...", "harness_manifest_id": "...", "agent_run_id": "...", "run_id": "...", "dashboard_url": "..." },
      "error": null
    }
  ],
  "next_cursor": null
}
```

List items omit the heavy `benchmarks`, `selected_tasks`, `source`, `harness`,
`gates`, and `run` fields; fetch the session by id when opening a draft.

---

## 8. `POST /api/v1/setup/sessions/{session_id}:start`

Optional body:

```json
{ "reason": "guided setup" }
```

Returns `202` with the **session resource** in `status: "starting"` and a
durable `job` object. `reason` is recorded on the run start action.

Immediately after the call:

```json
{
  "session_id": "setup_...",
  "status": "starting",
  "run_id": null,
  "job": {
    "job_id": "setup_...",
    "status": "queued",
    "phase": "queued",
    "attempt": 0,
    "max_attempts": 2,
    "cancel_requested": false,
    "phases": []
  },
  "progress": { "phase": "queued", "percent": 0, "message": "guided setup" }
}
```

The worker advances the job through the existing services:

1. `resolving` — `OnboardingService.resolve_source` (reusing a prior durable
   source when its checkout still exists).
2. `cloning` — only when a remote clone/checkout is actually needed.
3. `gates` — onboarding scan and the nine required gates via `start_scan`.
4. `freeze` — `OnboardingService.freeze` for a gated manifest.
5. `plan` — `RunService.create` (one arm per selected benchmark version, one
   model) then `RunService.plan`.
6. `queued` — `RunService.start`; the session gets `run_id` and
   `dashboard_url`, and the job becomes `succeeded`.

During the `plan` phase the reviewed concurrency resolution is frozen into the
sealed run spec, written to the `run.concurrency_resolved` event, and marked
`immutable: true` on the session. Starting a run never changes
`settings.max_workers`; applying the recommendation to worker concurrency is a
separate, explicitly confirmed action.

A rejected/unsupported manifest or a validation/planner failure marks the job
and session `failed` with the typed error, `fields`, and the failing phase. The
API never returns that as an HTTP error from the asynchronous start; read it
from `GET /setup/sessions/{id}` (`error`, `job.error`).

Run metadata contains `setup_session_id`, `assistant_harness`,
`benchmark_family`, `source_id`, and `scope` for correlation.

Start errors (validation at enqueue time):

| Status | Code | Meaning |
|---|---|---|
| `404` | `NOT_FOUND` | Unknown session id. |
| `409` | `CONFLICT` | The session already has a run (cancel the run instead) or no job can be enqueued. |

Onboarding/gate/planning failures are durable session state (`status=failed`),
not an HTTP error on the start call.

### 8.1 `POST ...:retry`

Retries a `failed` or `cancelled` session with its saved request/selection.
Returns `202` with a new `queued` job. Idempotent: an active job or an existing
run is returned unchanged (same `job_id` / `run_id`).

### 8.2 `POST ...:cancel`

Body: `{ "reason": "..." }`. A queued job becomes `cancelled` immediately and
the session status is `cancelled`. A running job gets `cancel_requested: true`
and stops at the next phase boundary (a blocking clone/gate process cannot be
interrupted mid-call); the session stays `starting` until then. A session that
already produced a run returns `409`; use the run cancel endpoint instead.

### 8.3 `GET .../job`

Returns `{session_id, status, progress, job}` for a lightweight poll. The full
session resource is the resume target after a reload.

### 8.4 `PATCH .../sessions/{session_id}`

Edits a `draft` or `failed` session without creating a new id. Every field is
optional and omitted fields keep their saved value. The merged body is
validated with the same rules as `POST /setup/sessions`; a validation failure
returns `422` and changes nothing.

```json
{ "trials_per_task": 2, "max_usd": 8.0, "actor": "alice" }
```

- `session_id`, `created_at`, project, and the legal state are preserved.
- `status` becomes `draft` and `error` is cleared; previous job rows remain as
  history.
- A changed model keeps an existing stored key reference only when the
  provider/base URL are unchanged and no new key was supplied. The raw key is
  never accepted back from a read.
- `Idempotency-Key` is honoured. The audit event records `changed_fields`,
  `status_before`, `status_after`, and the actor.

### 8.5 `POST .../sessions/{session_id}:duplicate`

Creates a new `draft` session from saved inputs. Body is optional:
`{ "reason": "...", "actor": "..." }`.

- Copied: repository/commit/subdir, benchmark versions, scope and task ids,
  model selection, budgets, assistant, and trial/verification controls.
- Not copied: jobs, job phases, run id/dashboard links, source/harness/agent
  links, results, errors, and audit history.
- Secrets are never copied in plaintext. An `api_key_env` name is copied (it is
  not a value); a stored key file is shared by reference through the resolved
  endpoint, never re-materialized into the new session record. Reference-counted
  deletion keeps it alive until the last endpoint/session that names it is gone.
- Returns `201` with the new session. `Idempotency-Key` is honoured.

### 8.6 `DELETE .../sessions/{session_id}`

Deletes a `draft` or `failed` session with no run and no active job. Query:
`actor` (optional, default `local`).

```json
{
  "session_id": "setup_...",
  "deleted": true,
  "already_deleted": false,
  "deleted_at": 1760000000.0,
  "previous_status": "failed",
  "jobs_deleted": 1,
  "endpoint_deleted": true,
  "secret_deleted": true,
  "audit_event_id": "evt_..."
}
```

- Cascade: setup job rows for the session are removed, then the session row.
- A session-owned endpoint is removed only when no other session references it.
- A session-scoped secret file is removed only when no endpoint or other
  session references that exact `secret-file://` path. Shared provider keys,
  registered endpoints, sources, harnesses, and audit events are never touched.
- Idempotent: repeating the DELETE returns `200` with
  `already_deleted=true` and the original `deleted_at`; an id that was never
  created returns `404`. A tombstone is retained for that answer.
- A `started` or `cancelled` session returns `409`; runs are deleted through the
  run API.

### 8.7 `GET .../sessions/{session_id}/events`

Returns the durable audit trail, oldest first:

```json
{
  "session_id": "setup_...",
  "items": [
    {
      "seq": 1,
      "event_id": "evt_...",
      "ts": 1760000000.0,
      "kind": "setup.session.edited",
      "actor": { "type": "user", "id": "alice" },
      "data": { "changed_fields": ["trials_per_task"], "status_before": "draft", "status_after": "draft" }
    }
  ],
  "next_seq": 1
}
```

Query `limit` defaults to `200` (`1..1000`). The endpoint returns `404` once the
session is deleted; the underlying events remain durable for auditors.

---

## 9. T3 wizard mapping

| Wizard step | API call |
|---|---|
| 1. Repository | render form; no API call until create (local paths are checked client-side only for UX). |
| 2. Benchmarks | `GET /setup/options` → `benchmark_versions`; choose `task_ids` when `scope=subset`. |
| 3. Model/provider/key | `GET /setup/options` → `providers`, `models`, `provider_keys`; send `model_ref` plus provider/base URL/key overrides. `POST /setup/provider:test-connection` proves catalog + minimal chat before start; `POST ...:rotate-key` and `DELETE .../key` manage a pasted/env key. |
| 4. Harness | `GET /setup/options` → `assistant_harnesses`; missing CLIs are shown with their `selection_hint`. |
| 5. Review | `POST /setup/sessions` with `auto_start:false`; render `progress`, `selected_tasks`, and `warnings`. |
| 6. Start | `POST /setup/sessions/{id}:start` → `202`; poll `GET /setup/sessions/{id}` (or `/job`), then navigate to `dashboard_url` and stream `/api/v1/runs/{run_id}/stream`. |
| Reload | `GET /setup/sessions` then `GET /setup/sessions/{id}`; a `starting` session with a job resumes polling from the server phase. |
| Edit | `PATCH /setup/sessions/{id}` for a `draft`/`failed` session; the wizard reuses the same id and starts from the saved inputs. |
| Duplicate | `POST /setup/sessions/{id}:duplicate`; the copy is a `draft` with no jobs or run links. |
| Delete | `DELETE /setup/sessions/{id}` after confirmation for a `draft`/`failed` session; `actions.delete.reason` explains disabled states. |
| Cancel | `POST /setup/sessions/{id}:cancel` while the job is queued/running. |
| Retry | `POST /setup/sessions/{id}:retry` for a `failed`/`cancelled` session with saved inputs. |

A client that wants one round trip may send `auto_start:true` on create; it
receives the `starting` session + job and polls the same way.

---

## 10. Limitations (honest MVP scope)

- A `running` job is not interrupted inside a blocking git clone or gate
  process. Cancellation is cooperative at phase boundaries; the API exposes
  `cancel_requested` rather than pretending the work stopped immediately.
- If the worker process dies mid-job, the durable job is requeued on the next
  worker start while its attempt budget remains; after that it is `failed`
  with `SETUP_JOB_LOST` and the attempt count.
- Assistant CLIs are detected on the API host. The MVP records the selection and
  exposes `installed`; it does not synthesize Claude Code/Codex/OpenCode
  manifests or bypass onboarding. The repository harness discovered by gates
  remains the executable under measurement.
- `GET /setup/options` does not probe provider `/models` endpoints and makes no
  network calls. Only configured endpoints are shown; use
  `POST /setup/provider:test-connection` for one explicit, classified probe.
- A connection test proves the catalog and one minimal chat completion. It does
  not measure latency or guarantee that every task will run; the run preflight
  remains the gate before queueing.
- Secret files are local-mode (`$BENCHY_HOME`). Cloud mode needs the existing
  keyring/KMS adapter seam; the API contract (`key_present`, env names) stays
  the same.
