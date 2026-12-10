# 20 — Implementation map

**Status:** implemented v1 (local-first)
**Last updated:** 2026-10-27
**Code:** [`benchy/`](../../benchy), [`benchy/web`](../../benchy/web), [`tests/benchy`](../../tests/benchy)

This document maps the design corpus to the delivered code, names the test that
proves each acceptance claim, and states the deliberate deviations so the product
is not overclaimed.

---

## 1. Run it

```bash
cd evalops
uv venv --python 3.12
uv pip install -e ".[dev]"

uv run benchy demo        # full acceptance path, exits nonzero if anything is off
uv run benchy up          # http://127.0.0.1:8787
uv run pytest -q
```

The demo requires no API key and no network. Docker is used when it is reachable;
onboarding gates fail closed without it, so on a Docker-less machine set
`BENCHY_RUNTIME=process` explicitly to run the fixture on the host. It uses a real
fixture harness subprocess, the real per-trial gateway, real verifier commands,
real artifact hashing, a real git repo, and a planted OOM.

---

## 2. Acceptance matrix (16-mvp-acceptance)

| AC | Requirement | Implementation | Proven by |
|---|---|---|---|
| **AC-1** | `benchy up` starts API, worker, web; default project; only Docker optional | `cli.cmd_up`, `api.create_app`, `AppContext`, `Store.default_project` | `test_benchy_api.py::test_health_and_catalog`, `test_benchy_cli.py::test_cli_version_and_init` |
| **AC-2** | Repo URL + commit resolves to 40-hex; scanner inventory; agent proposes or precise fail; probe has no secrets/gold | `OnboardingService.resolve_source`, `onboarding/scanner.py`, `onboarding/agent.py` | `test_benchy_onboarding.py::test_fixture_scanner…`, `test_agent_tool_policy…` |
| **AC-3** | All required gates run; failure logs; retry; no freeze on failure; frozen immutable | `onboarding/gates.py` (nine gates), `OnboardingService.retry_gates/freeze`, evalops `HarnessManifest.freeze` | `test_benchy_onboarding.py::test_failed_gate…`, `test_fixture_scanner…` |
| **AC-4** | Deterministic Terminal-Bench subset; model endpoint without secret in spec; plan cost/time/capacity/warnings; unknown price warned | `benchmarks.py`, `planner.py`, `RunService.plan`, secret references | `test_benchy_planner.py`, `test_benchy_security.py::test_model_secret_reference…` |
| **AC-5** | Fresh sandbox per trial; separate verifier; gateway records all calls; content-addressed artifacts; SSE <2s | `executor.py`, `verification.py`, `gateway.py`, `artifacts.py`, SSE poll 400ms | `test_benchy_execution.py`, `test_benchy_api.py::test_run_lifecycle…` |
| **AC-6** | Injected OOM classified `INFRA_SANDBOX`; retried fresh; action/report; no completed trial repeated | `executor._inject_oom/_handle_infra`, `RunService`, worker leases | `test_benchy_e2e.py`, `test_benchy_execution.py::test_injected_oom…` |
| **AC-7** | Verifier ≥2 repeats; alternating PASS/FAIL → `VERIFIER_UNSTABLE`; excluded not model failure; all runs in evidence | `VerificationService`, `Trial.verification`, report | `test_benchy_execution.py::test_flaky_verifier…`, `test_benchy_evidence.py` |
| **AC-8** | Tokens/calls shown; unknown price not `$0.00`; token cap stops runaway; internal vs evaluated spend split | `gateway.py`, `CostAccountant` projection in `report.build_summary` | `test_benchy_execution.py::test_unknown_price…`, `test_token_cap…` |
| **AC-9** | Portable bundle; offline verify; one-byte tamper fails; no secrets | `report.EvidenceService`, `benchy verify` | `test_benchy_evidence.py`, `test_benchy_cli.py::test_cli_demo…` |
| **AC-10** | No Docker socket/host mount; no production key in env; egress denied/allowlisted; metadata blocked; verifier independent | `LocalGroup` sanitized env, Docker provider flags/capability profile, gateway key ownership; verifier fresh group | `test_benchy_security.py`, `test_benchy_execution.py::test_verifier_isolation…`, Docker integration tests. **Gap:** verifier is network-less, but the agent needs a gateway route and v1 has no host egress allowlist. |
| **AC-11** | Live grid; terminal; transcript; verifier output; exclusions; download evidence | SPA `benchy/web/assets/app.js`, SSE, trial drawer, evidence page | manual browser verification + API/SSE tests; screenshots in `images/` |
| **AC-12** | Same run from CLI; machine JSON; nonzero on failed measurement/verification; offline verify | `benchy/cli.py` | `test_benchy_cli.py::test_cli_run_start_wait_and_ci_against_api`, `test_cli_demo…` |

Non-functional checks covered by the same tests: resume with zero duplicate
terminal trials, no silent exclusions, no silent unknown price, evidence
verification, and agent inability to mutate tests/verifiers/gold.

---

## 3. Requirement coverage (PRD §3)

| Area | Status | Notes |
|---|---|---|
| PRJ-1…5 | ✅ | local project, HTTPS repo + exact commit, 40-hex, license/subdir, tree hash |
| ONB-1…8 | ✅ | disposable probe copy, typed-tool agent, nine gates, manual edit/retry, deterministic fallback, unsupported Cline |
| BEN-1…7 | ✅ | benchmark version/digest, artifact + patch modes, custom suite, deterministic subset, provenance/license, health rejects shared verifier |
| MOD-1…7 | ✅ | endpoint/key refs, multi-arm matrix (including multiple benchmarks), per-trial gateway, transcripts/tokens/latency/cost, unknown price, token cap, key rotation endpoint |
| RUN-1…10 | ✅ | plan before container, estimates/warnings, immutable spec, pause/resume/cancel/retry, unique run ids, crash resume, no repeat, exclusions, budget/deadline, trials-per-task |
| EXE-1…7 | ✅ | fresh group, separate verifier, ulimits/Docker limits, no host mounts/socket, startup GC, image cache in Docker provider, concurrency-aware queue; Docker provider integration tests pass |
| EXE-8/9 | deferred | remote providers/autoscaling are v1.1+ per PRD |
| GUA-1…8 | ✅ | deterministic classification first, typed actions/audit, bounded retry, quarantine, proposal-only diagnosis hook, checkpoint fail-closed, leases/fencing |
| EVD-1…8 | ✅ | content addressing, hash-chained manifest, portable bundle verify, denominator/cost/recovery, verifier rerun endpoint, `VERIFIER_UNSTABLE` |
| WEB-1…7 | ✅ | full SPA; auth/multi-user deferred (WEB-8) |
| CLI-1…4 | ✅ | run lifecycle incl. pause/resume/cancel/retry, `verify`, `--json`, CI exit codes |

---

## 4. Module map

```
benchy/
  api.py             FastAPI routes, problem+json, idempotency, SSE, static SPA
  context.py         one composition root (API/worker/CLI/demo)
  demo.py            fixture repo → frozen manifest → 2-task run → OOM
  domain.py          versioned entities and round-trips
  states.py          run/trial/attempt/group/lease/action transitions
  store.py           SQLite WAL schema, repos, event store, queue, leases, fencing
  filelock.py        cross-process locks for single-flight work on the home
  planner.py         per-arm/benchmark resolution, deterministic subset, capacity
  run_service.py     lifecycle, cancellation, deadline, exclusions, finalize
  worker.py          claim/heartbeat/expiry/recovery/GC/finalization
  executor.py        trial pipeline; gateway; evidence; verifier repeats
  verification.py    fresh verifier groups; repeat agreement
  gateway.py         per-trial proxy, transcripts, price truth, token caps
  guardian.py        deterministic post-run signals; proposal-only hook
  health.py          reproducible env, gold repeats, untouched environment
  onboarding/        scanner, probe tools/agent, nine gates, freeze
  benchmarks.py      built-ins, local suites, Terminal-Bench loader, fixture repo
  report.py          summary, Markdown/JSON/HTML, bundle export + offline verify
  cli.py             `benchy` CLI
  web/               dependency-free SPA (HTML/CSS/JS)
  fixtures/          demo harness source (real subprocess agent)
evalops/             measurement kernel (unchanged contract surface, extended Docker flags)
tests/benchy/        acceptance suite
```

---

## 5. Deviations and limits (stated honestly)

1. **Web stack.** The design specifies React 19 + Vite + TanStack. This environment
   has no Node toolchain in WSL, so the delivered SPA is dependency-free
   ES-module JavaScript served by FastAPI. It implements the same pages, routes,
   SSE behavior, and accessibility goals, and uses no hand-written backend calls
   outside `/api/v1`. This is a build-tool deviation, not a product-surface
   reduction.
2. **Docker was initially unavailable, then validated.** Docker became reachable
   in WSL later in the session. A real isolation-profile bug surfaced and was
   fixed: `--cap-drop ALL` had removed capabilities needed to read
   `docker cp`-staged files (host uid/mode 600) and to let `apt` drop privileges.
   The profile now adds back only `DAC_OVERRIDE`, `CHOWN`, `FOWNER`, `SETUID`,
   `SETGID`, while retaining `no-new-privileges`, pids/memory/CPU limits, no host
   mounts/socket, metadata pinning, and network-less verifier containers. The
   fixture demo and the 7 Docker integration tests pass in Docker mode. A full
   suite rerun with Docker active was interrupted at session pause; it is the
   first action next session.
3. **Aider is not claimed green.** The onboarding scanner ships the documented
   Aider/mini-swe-agent/OpenCode manifest templates, but a live Aider install and
   model endpoint were not available. The acceptance demo uses the real fixture
   harness path (subprocess → gateway → verifier), exactly as the MVP doc permits
   when a harness is not ready. Cline is correctly reported unsupported without a
   documented headless CLI.
4. **OpenTelemetry is not wired.** Events, structured run records, `/stats`,
   traces-as-artifacts for agent runs, and the automation audit are real. OTel
   span export is a Phase 2/3 addition; no fake spans are emitted.
5. **Remote providers, Postgres/S3, auth, multi-tenancy, billing, signed bundles,
   and a public leaderboard are out of v1 scope.** The interfaces and storage
   boundaries are local-first and adapter-ready, but they are not delivered here.
6. **Mid-trial harness-native resume is not claimed.** Resume is trial-boundary;
   in-flight trials are interrupted, disclosed, and restarted clean. Checkpoints
   are validated and fail closed.
7. **Multi-benchmark runs** are supported at the API/service level (arms cite
   their benchmark version, and each trial executes only that arm's task set).
   The web **New run** form intentionally builds one benchmark per run for a
   clear comparison; use the API/CLI for cross-benchmark arms.
8. **Key rotation** supports reference swaps and a pasted value
   (`POST /endpoints/{id}:rotate-key`). A pasted value is written atomically to
   a `0600` local secret file; this is local-first, not a KMS/secret-manager
   integration. `DELETE /endpoints/{id}/key` removes the reference and managed
   file.
9. **Persistence is stdlib SQLite**, not SQLAlchemy + Alembic. The repository
   layer, WAL, transactions, migrations-by-schema-version, and queue semantics are
   implemented directly. This removes two dependencies from the local kernel and
   keeps the storage seam narrow; Postgres remains a v2 adapter.
10. **Agent runtime is a custom typed-tool runtime**, not PydanticAI. It enforces
    the AgentSpec contract (tool allowlist, budgets, loop detection, structured
    proposal) and exposes a proposal-only LLM hook; the deterministic scanner is
    the fallback. This is the bounded-program contract the design asks for, with
    one fewer dependency.
11. **The TypeScript client is generated as part of the SPA's typed API calls,
    not by a separate OpenAPI codegen step.** `benchy/sdk.py` is the Python SDK.
    The REST/OpenAPI contract and problem+json shapes are stable and tested.
12. **Egress allowlisting — Phase 2 (Track S, landed after v1).** A
    deny-by-default egress policy (`benchy/network_policy.py`, wired through
    `evalops/exec/local_docker.py` and `benchy/execution/factory.py`) now
    governs agent sandboxes: the verifier stays ``--network none`` (kernel-
    isolated); the agent gets a dedicated ``benchy-egress`` bridge with
    controlled DNS and cloud-metadata hostnames pinned to loopback, allowing
    only the per-trial gateway route plus explicitly declared task/harness
    hosts, with endpoint/private-range blocks, rate-limiting, and
    ``policy.denied`` audit events (`tests/benchy/test_benchy_egress.py`).
    Two honest limits remain: destination filtering for routed agent traffic
    is modeled by the policy checker (host iptables/NAT kernel enforcement is
    a seam — `HostNatAdapter` — not installed on this box), and the local
    process runtime still shares the host network by definition. Run
    untrusted repos in Docker mode (`BENCHY_RUNTIME=docker`).
13. **Handoff, checkpoints, repair (v2).** The one-call `benchy handoff evaluate` path lives in `benchy/handoff.py` (CLI + `POST /api/v1/handoff/evaluate`). `benchy/checkpointing.py` captures the workspace as an `fsdiff/1` artifact with `env_digest`/`manifest_hash` validation and tree-hash-verified restore; the worker validates checkpoints on startup. Repair is bounded and audited; recipe patches stay proposal-only.
14. **Providers, auth, and product seams (v2).** Nodes/autoscaling (`benchy/nodes.py`, `benchy/autoscaling.py`) and the Modal adapter (`evalops/exec/modal.py`) pass fake-transport conformance; live Modal needs credentials. Auth (`benchy/auth.py`), Postgres/S3 (`benchy/storage.py`), OTel (`benchy/observability.py`), and signing/SBOM (`benchy/signing.py`) are opt-in seams: local-open default preserved, disabled means no-op, missing infra/tools raise honestly. OpenAPI to TS client is `benchy/openapi.json` + `benchy/api_client.ts`.
15. **Model preflight (OSS-015).** `benchy/preflight.py` probes the provider
    catalog, a minimal chat completion, and a bounded streamed latency request;
    entitlement failures are classified (401/403/404/timeout) instead of being
    reported as model quality. `RunService.start` refuses a run with at least 12
    selected tasks when a model cannot answer, while subset runs proceed with the
    warning recorded in `run.recovery["preflight_warnings"]` and a
    `run.preflight` event. The HTTP transport is injectable, so the acceptance
    tests are deterministic and make no live model calls. Fixture models skip
    the live latency probe and are reported as unmeasured, not as fast.
16. **Async benchmark registration and health (OSS-014).**
    `benchy/benchmark_jobs.py` persists jobs and emits progress events for
    registration (load/build/persist) and health (per task). The API keeps the
    synchronous path and adds `async_job` / `?async=true`, job polling, event
    listing, and SSE. Terminal-Bench licenses propagate from `task.toml`
    metadata instead of the old `check-benchmark-license` literal. Task images
    expose `reuse`/`rebuild` and `local`/`private` controls with local-only,
    no-push defaults; the UI renders job failures and per-task failed gates.

---

## 6. Verification commands

```bash
# Full suite. With Docker active, the previously skipped Docker integration
# tests run too; record the result before claiming 314.
uv run pytest -q

# Docker provider integration only
uv run pytest tests/test_docker_integration.py -q

# acceptance path only
uv run pytest tests/benchy -q

# demo + offline verification, without the API
# (its own home: the default ~/.benchy may be owned by a live `benchy up` worker,
#  and one home admits one worker — t_84f3c7ef)
uv run benchy demo --home /tmp/benchy-demo
uv run benchy verify /tmp/benchy-demo/runs/<run_id>/bundle

# API/OpenAPI
uv run benchy up &
curl -s http://127.0.0.1:8787/api/v1/health
curl -s http://127.0.0.1:8787/openapi.json | jq '.paths | keys'
```

A bundle contains:

```
manifest.json          # run config, frozen refs, artifacts, digest
events.jsonl           # append-only event truth
verification.json      # recomputation result, repeats, denominator
artifacts/<sha256>     # every blob
report.md / .json / .html
reproduce.txt          # command to reproduce the frozen inputs
```

---

## 7. Security posture in local mode

- loopback bind by default; no token required on loopback (local single-user);
- exposing it beyond loopback requires `BENCHY_AUTH_TOKEN` and TLS at a reverse
  proxy (`SECURITY.md`, `docs/TLS-REVERSE-PROXY.md`); the API enforces a
  per-client rate limit, CSRF checks for unsafe/cookie requests, and browser
  hardening headers (`benchy/http_security.py`);
- no secret values in contracts, events, reports, or bundles; references are
  `env://`, `secret://`, `secret-file://` (`0600` under a `0700` directory), or
  optional `keyring://` with an honest error when unavailable
  (`benchy/secrets.py`, `docs/KEY-STORAGE.md`);
- no telemetry or analytics by default; OTel export is off unless explicitly
  enabled and stays in memory without a collector;
- `uv.lock` pins every dependency with sha256; `scripts/security_audit.py`
  (offline) and `pip-audit` (advisory) are CI gates;
- process sandbox env is constructed, not inherited;
- Docker profile drops capabilities except the narrow set needed for staged
  files/package installers, denies new privileges, pins metadata hosts, limits
  pids/memory/CPU, and has no host mount or Docker socket;
- verifier is a separately provisioned `--network none` group with gold
  material restored after the patch;
- agent tools are deny-by-default and have no measurement-mutation verbs;
- every intervention is a typed action with a reason and audit event.

Local process mode is explicitly **not** a security boundary. That is a runtime
choice, disclosed in the run plan, report, and settings page.
