# System health, issues, and capacity API (T6)

**Status:** backend contract for the T3 dashboard
**Base path:** `/api/v1`
**Scope:** local-first system observation. The API is read-only except
`POST /system/capacity:apply`, which changes the worker concurrency setting
only.

All endpoints accept an optional `project_id` query parameter. When omitted,
the local default project is used. Unknown project ids return the normal
`application/problem+json` 404 response. Host/Docker observations are
host-scoped; model endpoints, benchmark health, runs, trials, and actions are
project-scoped.

No endpoint returns secret values. Model endpoints expose a boolean
`key_present`; base URLs are stripped of userinfo, query strings, and
fragments. Docker labels are limited to the `benchy.*` namespace.

---

## `GET /health` (liveness and build identity)

Unauthenticated and rate-limit exempt. Returns `200` with `status: "ok"` while
the process is serving; `benchy health` turns that into exit `0`.

`build` names the checkout this process imported. It is derived from
`benchy.__file__` once at startup — never from the CLI caller's cwd:

```json
"build": {
  "commit": "2b7f5cecdfe8a20a62acaa38af37678a78c7036d",
  "dirty": false,
  "behind_origin_master": 0,
  "checkout": "benchy-service",
  "source": "git"
}
```

An installed copy has no checkout, so it answers from the commit its build
recorded:

```json
"build": {
  "commit": "9723f81b6188b71e0201a53aff141a8fe1e49954",
  "dirty": false,
  "behind_origin_master": null,
  "checkout": "site-packages",
  "source": "stamped"
}
```

- `checkout` is the directory *name* only. The endpoint is unauthenticated and
  rate-limit exempt, so no absolute path (and never a home directory) is
  exposed. The absolute path of the running service's checkout is printed on
  the service host by `ops/bin/benchy-service status` (its `server … cwd <dir>`
  / `inspected   : <dir> …` lines), which reads `/proc/<pid>/cwd` — `/health`
  never carries it.
- `source` says where the identity came from, and each value means one thing:
  - `git` — the package root *is* a checkout's top level (`benchy` sits
    directly under the repository root), so live git metadata is this package's
    own. A repository that merely **encloses** the package — a git-managed home,
    a dotfiles repo with a `site-packages` inside it — is not a checkout of this
    package: it answers `stamped` (with its own build stamp) or `unstamped`, and
    never that enclosing repository's `HEAD`.
  - `stamped` — the package was installed into `site-packages` (`install.sh` →
    `uv tool` / `pipx` / `pip`) and carries the commit its **build** recorded
    (`benchy/_build_stamp.json`, written by `setup.py`'s `build_py`). `commit`
    is the SHA of the tree the wheel was built from and `dirty` says whether a
    **tracked** file in that tree differed from `HEAD` — untracked files are
    ignored, matching `git describe --dirty`, because the stamp names a commit
    rather than fingerprinting the build directory. The stamp is what the build
    *knew*, not a signature: anyone can rebuild a wheel with any stamp, so read
    it as attribution — "this is the code that was built" — not as attestation.
  - `unstamped` — neither applies: no checkout and no build stamp. `commit`,
    `dirty` and `behind_origin_master` are `null`, and that is a statement that
    the build cannot name itself, not a claim that it is current.
- `behind_origin_master` counts against the **local** `origin/master` ref only;
  no request path runs `git fetch`. `null` when that ref does not exist, and
  always `null` for a `stamped` install — a wheel has no checkout to compare
  against, so it never claims freshness.
- Drift never changes `status`. The watchdog restarts on a non-ok health, so a
  stale-but-healthy server would be restart-looped; `benchy doctor` reports a
  non-required `stale checkout` warning instead.

---

## `GET /system/health`

Returns one structured snapshot with per-check `pass` / `warn` / `fail` and a
top-level `ok` flag. `ok` is `true` when no check is `fail`; warnings do not
make the system unusable.

```json
{
  "generated_at": 1800000000.0,
  "ok": true,
  "status": "pass",
  "version": "2.1.0",
  "project_id": "proj_local",
  "checks": [
    {
      "id": "api",
      "status": "pass",
      "detail": "Benchy 2.1.0 is serving the API",
      "data": { "version": "2.1.0", "product": "benchy", "pid": 1234 }
    }
  ],
  "summary": { "pass": 9, "warn": 0, "fail": 0 }
}
```

`status` is `pass`, `warn`, or `fail` (worst check wins). Check ids are stable
and always appear in this order:

| id | Meaning | `data` highlights |
|---|---|---|
| `api` | process/API version | `version`, `product`, `pid` |
| `worker` | worker loop | `running`, `holder_id`, `node_id`, `executed`, `cycles`, `active_leases` |
| `runtime` | selected execution driver | `driver`, `configured`, `isolated` |
| `docker` | Docker CLI/daemon reachability | `cli_present`, `reachable`, `server_version`, `running`, `benchy_running`, `containers`, `truncated`, `error` |
| `host` | CPU/load/memory/disk | `cpu.count`, `cpu.load_1m`, `cpu.load_per_cpu`, `memory.total_mb`, `memory.available_mb`, `disk.free_mb` |
| `capacity` | resource-aware local capacity | `total`, `used`, `available`, `active`, `recommendation` |
| `models` | configured endpoints and key presence | `configured`, `models`, `keys_present`, `keys_missing`, `providers`, `endpoints` |
| `benchmarks` | benchmark/task health summary | `healthy`, `broken`, `unknown`, `tasks`, `broken_tasks` |
| `runs` | recent run counts/statuses | `sampled`, `counts`, `active`, `recent` |

Semantics used by the checks:

- **worker**: a stopped worker is `fail`; queued trials will not execute.
- **docker**: unreachable Docker is `fail` when `runtime=docker` is explicitly
  configured, `warn` under `runtime=auto` (process fallback is available), and
  `pass` under `process` / `simulated`.
- **host**: `warn` on low memory/disk or high load; `fail` when memory, disk, or
  load is critical.
- **capacity**: `fail` when no concurrent trial fits.
- **models**: no configured endpoints or missing key references are `warn`
  (key values are never read into the response).
- **benchmarks**: any broken task is `warn`; unknown health is disclosed but
  not treated as broken.

---

## `GET /system/issues`

Aggregates actionable issues from recent project runs plus current system
health.

Query parameters:

| Parameter | Type | Default | Notes |
|---|---|---|---|
| `project_id` | string | local project | Project scope |
| `severity` | string | all | `critical`, `warning`, `info`; comma-separated accepted; `warn` is an alias for `warning` |
| `limit` | int | `100` | `1..1000`; applied after severity filtering |

```json
{
  "generated_at": 1800000000.0,
  "project_id": "proj_local",
  "filters": { "severity": ["critical", "warning"], "limit": 100 },
  "counts": { "critical": 1, "warning": 3, "info": 0, "total": 4 },
  "returned": 4,
  "truncated": false,
  "items": [
    {
      "issue_id": "iss_0123456789abcdef",
      "kind": "guardian_action",
      "severity": "critical",
      "code": "ESCALATION",
      "title": "Guardian escalation requires review",
      "detail": "critical signal requires operator review",
      "source": "guardian",
      "run_id": "run_...",
      "task_id": "write-greeting",
      "trial_id": "trial_...",
      "action_id": "act_...",
      "action_type": "ESCALATE",
      "benchmark_version_id": null,
      "failure_class": null,
      "created_at": 1800000000.0,
      "links": {
        "run": "/api/v1/runs/run_...",
        "trial": "/api/v1/runs/run_.../trials/trial_...",
        "task": "/api/v1/runs/run_.../trials?task_id=write-greeting",
        "action": "/api/v1/runs/run_.../actions?action_id=act_..."
      }
    }
  ]
}
```

`counts` always describes the full issue set before severity filtering;
`returned` and `truncated` describe the page. Items are sorted by severity
(`critical`, `warning`, `info`) then newest first.

Issue sources and codes currently include:

| `kind` | `code` | Severity |
|---|---|---|
| `worker` | `WORKER_DOWN` | critical |
| `docker` | `DOCKER_DOWN` | critical when `runtime=docker`, warning under `auto`, info under explicit process/simulated |
| `capacity` | `CAPACITY_EXHAUSTED` | critical |
| `benchmark` | `BROKEN_TASK` | warning |
| `guardian_signal` | Guardian Tier B code, e.g. `LATENCY_DRIFT`, `MISSING_EVIDENCE` | mapped from Guardian `critical` / `warn` / `info` |
| `guardian_action` | `ESCALATION`, `PROPOSAL_REVIEW`, `TASK_QUARANTINED`, `ACTION_FAILED` | critical / warning |
| `exclusion` | `EXCLUDED_TRIAL`, `PREFLIGHT_EXCLUDED_TASK`, `EXCLUSION_WITHOUT_REASON` | warning; critical for some infra failures and for missing reasons |
| `unknown_price` | `UNKNOWN_PRICE` | warning |

Guardian signals come from `run.recovery.guardian` (with the finalized report
summary as a fallback) plus mid-run `health.gate` events whose codes are not
already in the finalized digest. Actions come from the persisted run actions.
Planner preflight exclusions (`PREFLIGHT_EXCLUDED_TASK`) carry the planner's
reason, and runtime exclusions always carry the trial's recorded reason; an
excluded trial with no reason is a critical integrity issue. `BROKEN_TASK`
links to the benchmark health endpoint, not to a run.

---

## `GET /system/capacity`

Returns host headroom, current activity, and an explained recommendation.

Query parameters (all optional):

| Parameter | Type | Notes |
|---|---|---|
| `project_id` | string | Active trials/actions are project-scoped |
| `run_id` | string | Use that run's selected task resources and explicit `concurrency.max_trials` |
| `per_task_cpus` | float > 0 | What-if override for per-task CPU |
| `per_task_memory_mb` | int > 0 | What-if override for per-task memory |
| `requested` | int > 0 | Upper bound; explicit requests are never exceeded |

```json
{
  "generated_at": 1800000000.0,
  "project_id": "proj_local",
  "run_id": null,
  "runtime": { "driver": "docker", "isolated": true },
  "host": { "cpu": {}, "memory": {}, "disk": {} },
  "capacity": {
    "source": "benchy.planner.local_capacity",
    "total": { "cpus": 7.0, "memory_mb": 13000, "containers": 8 },
    "used": { "cpus": 2.0, "memory_mb": 1024, "containers": 2 },
    "available": { "cpus": 5.0, "memory_mb": 11976, "containers": 6 },
    "headroom_note": "local_capacity already reserves about one CPU and 15% of RAM ..."
  },
  "active": {
    "runs": 1,
    "trials": 3,
    "in_use_trials": 2,
    "containers": 2,
    "benchy_containers": 2,
    "docker_containers": 5,
    "groups": 2,
    "samples": [
      {
        "run_id": "run_...",
        "trial_id": "trial_...",
        "task_id": "write-greeting",
        "state": "RUNNING",
        "in_use": true
      }
    ]
  },
  "per_task": { "cpus": 1.0, "memory_mb": 512, "source": "active_trials" },
  "worker": { "max_workers": 4 },
  "recommendation": {
    "concurrency": 5,
    "reason": "recommend 5 concurrent trial(s): 5 slot(s) by CPU ...",
    "capped_by": "cpu",
    "safe_cap": 8,
    "requested": null,
    "per_task": { "cpus": 1.0, "memory_mb": 512 },
    "slots": { "cpu": 5, "memory": 23, "containers": 6, "resource": 5 }
  }
}
```

### Recommendation rules

`recommend_concurrency()` in `benchy/system_health.py` is a pure function:

1. compute CPU slots = `floor(available_cpus / per_task_cpus)`;
2. compute memory slots = `floor(available_memory_mb / per_task_memory_mb)`;
3. use Docker/container headroom as the third slot count;
4. take the minimum, clamp to the safe local cap (at most 16), and additionally
   clamp to an explicit `requested` value when one is present;
5. return `concurrency`, `reason`, `capped_by`, `slots`, and the per-task
   requirements. `capped_by` is one of `cpu`, `memory`, `containers`,
   `safe_cap`, `requested`, `insufficient_resources`, or `docker`.

When Docker is the configured runtime and its daemon is unreachable, the
recommendation is `0` with `capped_by="docker"` and a reason naming the
unreachable daemon. Under a process/simulated runtime Docker reachability is
irrelevant and does not reduce the recommendation.

`per_task` source is `query` when an override was supplied, `run` when
`run_id` supplied selected task resources, `active_trials` when resources came
from currently active trials, otherwise `default` (1 CPU / 512 MB).
`local_capacity()` already leaves headroom for the API/worker; the total is
also capped by live `MemAvailable`, and in-use trial requirements are
subtracted again.

The recommendation is **advisory for planning**. It does not mutate an
immutable run spec, a saved plan, or `concurrency.max_trials`. Existing
planner behavior is unchanged.

### Auto-concurrency for a new run

`benchy/concurrency.py` consumes this recommendation at plan/review time. A new
run's concurrency carries one provenance value:

| provenance | When | Behavior |
|---|---|---|
| `recommended` | the user did not set concurrency and a slot fits | the value equals `/system/capacity` |
| `explicit` | the user set `concurrency` | never changed by a recommendation, even above/below it |
| `default` | no slot fits (for example Docker is down) | a disclosed conservative fallback so review can continue |

The setup review payload exposes `concurrency.concurrency`, `source`,
`provenance`, `reason`, `recommended`, `recommendation_reason`, `blocked`, and
`immutable`. The same fields are also written to the `run.concurrency_resolved`
event and to the run spec. Once a run is planned or running, its concurrency is
immutable; changing worker concurrency is a separate, confirmed action.

---

## `POST /system/capacity:apply`

Applies a concurrency value to the worker setting (`settings.max_workers`). It
never rewrites a running plan or an immutable run spec.

Request body (all fields optional):

```json
{ "max_workers": 4, "confirm": true, "reason": "apply recommended local concurrency" }
```

`concurrency` is accepted as a dashboard-friendly alias for `max_workers`
(`max_workers` wins if both are supplied). If both are omitted, the current
capacity recommendation is used **only when `confirm` is `true`**; otherwise the
request is refused with a 422 problem response and a `confirm` field explaining
the requirement. An explicit value is itself the confirmation and does not need
the flag. The value is clamped to `1..64`; if capacity recommends `0` and no
explicit value was supplied, the request is refused instead of silently
oversubscribing.

The endpoint accepts the same optional `run_id`, `per_task_cpus`, and
`per_task_memory_mb` query parameters as `GET /system/capacity`, supports
`Idempotency-Key`, and returns:

```json
{
  "ok": true,
  "project_id": "proj_local",
  "previous_max_workers": 2,
  "max_workers": 4,
  "requested_max_workers": 4,
  "applied_from": "explicit",
  "confirmed": true,
  "reason": "apply recommended local concurrency",
  "applied_to": "settings.max_workers",
  "running_plans_unchanged": true,
  "note": "Only the worker concurrency setting changed. Immutable run specs and already-planned trials keep their explicit values.",
  "capacity": { "...": "same shape as GET /system/capacity" }
}
```

Changes are persisted in the store's settings KV (`max_workers`) and take
effect for future worker claims. In-flight trials are not interrupted.

---

## Error behavior

Errors use the existing RFC 7807-style `application/problem+json` shape.
Invalid `severity`, unknown `run_id`, invalid `limit`, or an impossible apply
return `422`; unknown projects return `404`. The existing opt-in
`BENCHY_AUTH_TOKEN` middleware applies to these routes like every other
`/api/v1` route.

## Known limitations

- Docker observation is best-effort and time-bounded (8s CLI timeout); a slow
  daemon can make a health request wait for that timeout.
- Host capacity comes from `benchy.planner.local_capacity()` plus live
  in-use trial requirements. It does not reserve memory for external
  processes.
- Guardian signals are only present after Guardian observation (finalization
  or mid-run Tier B emission); an in-flight run with no signals yet can still
  have exclusion/unknown-price issues from its trial rows.
- The recommendation is not injected into an existing run. New runs created
  through guided setup use it when the user leaves concurrency blank; the
  dashboard can also call `capacity:apply` (with `confirm`) to raise/lower the
  worker limit. Per-run `concurrency` remains explicit once chosen, and a
  planned or running run is never rewritten.
- Issue scanning covers the most recent 100–500 runs (depending on `limit`),
  not the entire database history.
