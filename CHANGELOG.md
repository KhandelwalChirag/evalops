# Changelog

All notable changes to this project are documented here.

## 2.1.0 — 2026-11-16

**Release status:** locally verified release preparation. The wheel and sdist
are built and installed in a clean virtualenv, but they are **unsigned and
unpublished**. Tagging `v2.1.0` and publishing release notes to a public host are
blocked on OSS-008 (public install/package-name decision) and OSS-009 (public
repository/site). GitHub Actions CI was not executed from this host; local gates
are green. There is still **no real coding-agent PASS**: OSS-004 is blocked on
model quality, so the fixture demo and the real-agent FAIL runs are the only
evidence in this release.

### Added
- **Security baseline (OSS-011)** — `SECURITY.md`, dependency audit
  (`benchy/supply_chain.py`, `scripts/security_audit.py`, `make audit`) with an
  offline pinned/hashed `uv.lock` invariant and an honest `skipped` result from
  `pip-audit` when the advisory database is unavailable, opt-in shared-token
  auth, log redaction, verifier `--network none` tests, and a CI `security` job.
  Runbooks: `docs/TLS-REVERSE-PROXY.md`, `docs/KEY-STORAGE.md`.
- **Control-plane HTTP hardening** (`benchy/http_security.py`) — per-client
  token-bucket rate limiting with `429`/`Retry-After`, trusted-proxy handling
  for `X-Forwarded-For`, CSRF origin checks plus a signed double-submit pair for
  cookie sessions, and browser hardening headers (CSP, framing, nosniff).
- **Secret reference resolver** (`benchy/secrets.py`) — `env://`, `secret://`,
  `secret-file://` (atomic `0600` writes, `0700` dirs, escape/symlink refusal,
  mode tightening), and optional `keyring://` with an honest error instead of a
  plaintext fallback. Raw keys in `api_key_ref` are rejected at the API.
- **Provider/key validation UX (OSS-016)** — `POST
  /setup/provider:test-connection` (alias `/models:test-connection`) classifies
  `unauthorized`, `forbidden`, `not_found`, `timeout`, `unreachable`, and
  `model_not_listed` without echoing secrets. Keys can be rotated/replaced or
  deleted idempotently, with every mutation audited in
  `BENCHY_HOME/audit/keys.jsonl`. The guided-setup UI exposes Test connection,
  Rotate/Replace, and Delete with disabled reasons and never renders a stored
  value.
- **Model and cost preflight (OSS-015/OSS-017)** — `benchy/models preflight` and
  `benchy run preflight` (plus `POST /api/v1/models:preflight` and
  `POST /api/v1/runs:preflight`) probe entitlement/latency and estimate full vs
  subset cost before a run. Full runs (>=12 tasks) are refused on a failed model
  preflight; unknown prices remain `UNKNOWN`, never `$0.00`.
- **Async guided setup (OSS-001/OSS-002)** — `POST
  /api/v1/setup/sessions/{id}:start` returns `202` with a durable setup job and
  honest phases (`resolving`, `cloning`, `gates`, `freeze`, `plan`, `queued`);
  polling/SSE progress survives reload, and cancel/retry/edit/duplicate/delete
  are idempotent and audited.
- **Assistant incident UI and approval flow (OSS-003)** — ask the assistant on a
  failed run, trial, or issue; render diagnosis, evidence, confidence, and
  recommended actions; approve/reject a **proposal-only** action through the
  existing run-actions API with the approving actor recorded, plus a safe trace
  viewer. Nothing is auto-executed.
- **Live setup-assistant hardening (OSS-007)** — per-run
  `HOME`/`TMPDIR`/`XDG_*` isolation for Claude Code, Codex, and OpenCode; an
  optional CLI version pin (`--assistant-version`); process-group timeout and
  cancellation; OpenCode's no-tool `benchy-setup` agent plus `--standalone`;
  host-secret scrubbing in traces; assistant-vs-baseline comparison and
  gate-repair counts in reports; and an explicit server/UI “assistant
  unavailable — deterministic fallback” state. Live OpenCode 2.3.0 runs against
  mini-swe-agent and Aider are recorded in `docs/benchy/assistant-setup.md`.
- **Async benchmark registration and health (OSS-014)** — durable jobs with
  honest phases, per-task/per-image progress, failure detail, polling and SSE
  endpoints. Terminal-Bench license propagation reads `task.toml` metadata
  instead of the `check-benchmark-license` placeholder; mixed/undeclared
  licenses are disclosed. The benchmarks UI runs registration and health as jobs
  and renders per-task failed gates. Task images support `reuse`/`rebuild` cache
  policies and `local`/`private` tag namespaces, defaulting to local reuse with
  no registry push.
- **Auto-concurrency for new runs (OSS-013)** — guided setup uses the
  `/system/capacity` recommendation when concurrency is left blank and records
  provenance (`recommended` / `explicit` / `default`) plus the reason in the
  setup session, review payload, run spec, and `run.concurrency_resolved` event.
  An explicit value and a planned/running run are never rewritten; applying
  worker concurrency still requires an explicitly confirmed
  `POST /system/capacity:apply`.
- **Retention and disk safety** — `benchy clean` / `benchy/retention.py` is
  dry-run-first for runs, content-addressed artifacts, stopped `benchy-*`
  containers, and `benchy-harness-*` images, with `--older-than`, `--keep-last`,
  `--yes`, and JSON output. Active runs/leases, verified evidence, the home
  directory, shared artifacts, and unknown Docker objects are never removed
  (`docs/RETENTION.md`). A `statvfs` preflight warns under
  `BENCHY_DISK_WARN_GB` (default 10 GB) and refuses to start under
  `BENCHY_DISK_ERROR_GB` (default 2 GB), recorded as `recovery.disk` and
  `run.disk_warning` / `run.disk_blocked`.
- **Real harness E2E matrix (OSS-006)** — `scripts/harness_matrix.py` and
  `docs/HARNESS-MATRIX.md` run mini-swe-agent (no-git image), Aider, and
  OpenCode cells through a real benchmark task and re-verify every bundle.
  `--require-pass` prevents an all-skipped matrix from looking green; the nightly
  CI `harness-matrix` job asserts Docker and uploads the matrix and bundles.
- **Recovery operator runbook and tests** — `docs/RECOVERY.md` and
  `tests/benchy/test_benchy_recovery.py` cover worker crash/restart, lease
  expiry, live and dead-worker preemption, exclusion evidence, and idempotency
  on the simulated runtime.
- **Launch documentation set (OSS-019)** — rewritten README quickstart for
  install → `benchy up` → guided setup → run → verified evidence;
  `docs/QUICKSTART.md`, `docs/LIMITATIONS.md`, `docs/EXAMPLE-REPORT.md` with a
  committed real-model canary bundle, `docs/DOCS-VERIFICATION.md` with the
  command → result record, and `docs/LAUNCH-POST.md`. Real guided-flow
  screenshots/GIF captured from Chromium, plus
  `tests/benchy/test_oss_docs_contract.py` to keep documented commands, links,
  assets, and example bundles honest.

### Changed
- Derived harness images are built with `benchy.managed=true` and
  `benchy.harness-image=true` labels for strict ownership checks.
- Package, `benchy.__version__`, `evalops.__version__`, `uv.lock`, and the
  exported OpenAPI document report `2.1.0`.
- `uv.lock` is refreshed to the 2.1.0 project version; all registry packages
  remain pinned and hashed.

### Fixed
- **Terminal-Bench task triage (OSS-005).** The loader preserves binary gold
  fixtures (layout-config-recreation2), stages harness-owned gold in non-root
  task images via a root fallback (risk-scorer-replay), and parses Harbor
  artifact mappings `{source, exclude}` once in the loader for both health and
  scored runs (vpp-loss-divergence). Service-backed artifacts are refused at
  registration with the multi-container reason (payments-pipeline-fix) instead
  of producing a literal dict path. Binary artifact preservation was re-verified
  on pretrain-shard-corruption and vf2-speedup-networkx; the unsupported task in
  the 12-task provenance was replaced by session-window-debug. Full triage in
  `docs/BENCHMARK-TRIAGE.md`.
- **CLI preemption of a live trial (issue #24).** `benchy nodes preempt` writes a
  durable `preempt_requests` row per affected trial; the worker that owns the
  lease captures a real `MID_TRIAL` checkpoint on its next tick; the CLI waits
  (bounded, `--checkpoint-timeout`, default 10s) for an explicit
  `DONE`/`FAILED`/`UNAVAILABLE` outcome. Requeue/exclusion reasons state exactly
  whether a checkpoint was captured. Mid-trial resume is still not implemented,
  so a preempted trial restarts clean either way.
- **No silent exclusions on recovery.** Lease expiry, worker restart, and node
  preemption write exclusion evidence (`trial.excluded` + artifact hash) for
  every trial driven to `DEAD`, honour the frozen `retries.max_infra` budget, and
  expose per-trial outcomes in `run.recovery.recovery_audit` and a
  `worker.recovered` rollup event.
- **Fencing across attempts.** Fences are tracked per `(trial, attempt)`, so a
  preempted attempt that is still unwinding cannot write with the requeued
  attempt's fence and corrupt its state.
- **Recovery idempotency.** Startup checkpoint validation no longer re-emits
  verdicts on every pass; a restarted worker reclaims only leases held by its own
  identity and leaves other workers' live leases to TTL expiry.

### Verification and known limitations
- Locally run release gates: full `pytest -q`, `tests/test_docker_integration.py`,
  and `tests/launch` with Docker 29.7.2. Exact counts, artifact hashes, and the
  clean-install checks are in
  [`docs/RELEASE-2.1.0.md`](docs/RELEASE-2.1.0.md).
- **No real coding-agent PASS.** OSS-004 is blocked on model quality: five real
  scored trials on four healthy Terminal-Bench tasks produced
  `MODEL_FAIL` and no PASS. The release does not relabel fixture passes as real
  agent results.
- **Unsigned, unpublished artifacts.** The wheel/sdist have SHA256 checksums and
  an offline CycloneDX SBOM derived from `uv.lock`, but no Sigstore/cosign or
  Ed25519 release signature. No package index upload, GitHub release, public
  release notes, or `v2.1.0` tag exists; those steps are blocked on OSS-008 and
  OSS-009.

## Benchy 2.0.0 — handoff evaluation, repair, checkpoints + Phase 2–4

### Added
- **Handoff evaluation** (`benchy handoff evaluate`, `POST /api/v1/handoff/evaluate`):
  repository URL in → isolate/clone → exact commit → deterministic scan + agent
  proposal → nine gates → frozen manifest → task health → plan → run →
  verifier repeats → bounded repair → verified evidence bundle. One command
  replaces the manual onboarding→run→repair→verify chain.
- **Full checkpoints** (`benchy/checkpointing.py`): workspace `fsdiff/1`
  capture as a content-addressed artifact, fail-closed validation against
  `env_digest` + `manifest_hash`, tree-hash-verified restore, worker startup
  validation with `checkpoint.accepted`/`checkpoint.rejected` audit events,
  and `benchy handoff checkpoints` preview-restore. Legacy workspace-less
  checkpoints validate for trial-boundary resume but fail closed on restore.
- **Repair** (`benchy/handoff.py`): bounded, audited executor for
  `RESTART_TRIAL`/`REQUEUE`, `REBUILD_ENV` (checkpoint invalidated), `QUARANTINE_TASK`,
  `RAISE_TIMEOUT` (recorded wall-clock extension), `ESCALATE` (human queue),
  `PROPOSE_RECIPE_PATCH` (proposal-only; never mutates measurement).
- **Egress allowlist** (`benchy/network_policy.py`): deny-by-default, gateway-only
  agent bridge, metadata/private-range blocks, verifier `--network none`,
  `policy.denied` audit, rate limits. Process runtime discloses host networking.
- **Planted failures** (`benchy/planted.py`): 10 deterministic fixtures with
  expected taxonomy + repair, agent metrics (detection, false-positive, repair),
  Guardian Tier B drift heuristics, Tier C digest-only proposals, and the cost
  dashboard (evaluated/internal split, per-task/per-trial, accuracy).
- **Providers + autoscaling** (`benchy/nodes.py`, `benchy/autoscaling.py`):
  `NodeManager` (capacity, reserve/release, drain/preempt with
  checkpoint-before-preempt `NODE_LOST` requeue), autoscaler policy with
  `node.*`/`action.*` events and run cost ceilings, Modal adapter (conformance
  via fake transport; live conformance needs `MODAL_TOKEN_*`), Nebius registry
  (explicitly unsupported), `benchy providers|nodes|autoscale` CLI, nightly CI
  (docker/provider/agent-eval) + `.github/actions/benchy`.
- **Productization seams** (`benchy/auth.py`, `benchy/storage.py`,
  `benchy/observability.py`, `benchy/signing.py`): opt-in token auth
  (`BENCHY_AUTH_TOKEN`) + GitHub OAuth helper, per-project isolation, Postgres/S3
  adapters behind env flags, OTel spans/metrics/redaction (disabled = no-op),
  HMAC/Ed25519/Sigstore signing + SBOM sidecars, OpenAPI + typed TS client,
  and the multi-benchmark arm builder.

### Changed
- Worker recovery validates checkpoints on startup; `GET /api/v1/runs/{id}` and
  the handoff routes expose checkpoint inventory. `benchy demo` and Docker mode
  remain the isolated runtime; `BENCHY_RUNTIME=process` is disclosed as not a
  security boundary.
- Harness runtime images: Docker agent groups use a cached derived image keyed
  by base image id + harness name/version/content hash, with the harness
  preinstalled; a missing base image or failed build is `INFRA_ENV`, never a
  harness-less trial. Trial timeouts resolve run override → task agent timeout
  → manifest fallback, clamped by the run wall-clock budget and an 8-hour
  ceiling, and are disclosed in events/reports. See
  [`docs/HARNESS-PORTABILITY.md`](docs/HARNESS-PORTABILITY.md).

### Verification
- `benchy handoff evaluate --repo fixture://demo-harness` → `COMPLETED`, 2/2
  scored, bundle verified (15 artifacts).
- `benchy demo` (Docker) → `COMPLETED`, 2/2, OOM recovered, bundle verified.
- Full `pytest -q` with Docker active is the integration gate.

## Benchy 1.2.0 — complete local-first product

Benchy is now a complete end-to-end product on top of the evalops kernel: repo
onboarding, nine deterministic gates, frozen manifests, planning, a durable
worker with leases/fencing, isolated verifier repeats, a per-trial model gateway,
Guardian recovery, live web console over SSE, reports, portable evidence bundles,
and a CLI with CI exit codes.

### Added
- **Benchy control plane** (`benchy/`): FastAPI API, SQLite WAL event/queue
  store, immutable run specs, deterministic planner, worker/leases, trial
  executor, Guardian signals, task health gates, onboarding scanner + typed-tool
  agent, benchmark registry, report/evidence export, Python SDK.
- **Web control surface** (`benchy/web`): dependency-free SPA with onboarding
  wizard, run console/trial grid/event timeline/live terminal, trial drawer
  (terminal, transcript, verifier repeats, files, recovery), evidence viewer,
  report, compare, benchmarks/models/harnesses/agents/settings.
- **CLI** (`benchy`): `up`, `demo`, `init`, `verify`, run lifecycle, harness
  scan/freeze, benchmarks, models, agents, settings, strict `ci`.
- **Acceptance demo**: fixture repo → frozen manifest → 2 tasks → planted OOM
  recovery → verifier repeats → verified bundle, with no Docker or API key.
- **Evidence**: hash-chained manifest, content-addressed artifacts, events,
  root reports, offline `benchy verify`, secret scan, verifier-repeat summary.
- **Health**: reproducible environment, gold repeats, untouched-environment
  failure gate; broken tasks excluded with reasons.
- **Docker security profile**: cap drop, no-new-privileges, pids/memory/CPU
  limits, metadata host pinning, label-scoped reconcile.

### Changed
- Root README rewritten for the Benchy product; design docs gain an
  implementation map with acceptance coverage and honest deviations.
- `pyproject.toml` adds FastAPI/Uvicorn runtime deps, the `benchy` console
  script, package data, and the `benchy` package.

### Verification
- Before Docker became available: 307 passed (241 evalops kernel + 66 Benchy),
  7 Docker integration tests skipped.
- After Docker became available: the 7 Docker provider integration tests pass
  (7/7) and the fixture demo passes in Docker mode.
- Full `pytest -q` rerun with Docker active was interrupted at session pause;
  run it first next session (expected 314 passed, 0 skipped) before claiming that
  number.

## Unreleased

Real-harness readiness: a free OpenRouter model completed the full pipeline and
produced the first **scored** Terminal-Bench trial (FAIL, 7/11 tests, no
exclusions). Eight defects that only real containers and a real agent could
expose were found and fixed.

### Fixed
- **`benchy up` announced success before it bound the port.** On a taken port it
  printed the dashboard banner ("starting at …", "Dashboard: …", "Press Ctrl-C
  to stop") and uvicorn's "Application startup complete" *before* the bind, then
  died with a raw `[Errno 98] address already in use` and exit `3` — the same
  code `benchy health` uses for "API unreachable". `benchy up` now binds first,
  serves from that same socket, prints one product-level line naming the port as
  taken with the remedy (`benchy up --port N`), and exits `5`.
- **Model ids were rejected by litellm.** litellm reads the first path segment
  as a provider name, so `nvidia/nemotron-3-ultra-550b-a55b` failed with
  "LLM Provider NOT provided" on an OpenAI-compatible endpoint. The adapter now
  routes ids through litellm's `openai` provider (which also keeps every call
  on the evalops gateway) and users write plain model ids.
- **The models leaderboard could mis-count.** A cell that reads "8/11" is a
  failure, not a pass; counts now come from the verdict, and the newest run
  per (suite, model) wins instead of whichever run was read last.
- **A test failure could be classified as infrastructure.** The verifier rule
  `no such file or directory → retryable verifier fault` matched a test body
  raising `FileNotFoundError` — inverting a real loss into an exclusion. The
  rules now prefer "tests ran and failed" over any infrastructure-looking
  pattern, and `[Errno 2]` is a model failure.
- **Local gold patches only applied on the fake provider.** The `fsdiff/1`
  format is now applied by the Docker provider too (no git required), so one
  gold file works on every provider.
- **Nested artifact paths were staged by basename**, so Terminal-Bench tasks
  declaring `/app/app` or `/app/drift_monitor` reported "no declared artifacts"
  even after a correct gold solution. Staging now mirrors the declared path;
  Docker and the fake provider share one contract.
- **Gateway relayed the harness placeholder key** instead of the real upstream
  credential, so every real-provider call would 401. The gateway now owns
  upstream credentials and never forwards the sandbox's `Authorization` header.
- **Gateway crashed on gzip responses** (`UnicodeDecodeError` in the relay
  thread, which reset the harness connection mid-trial). Bodies are decompressed
  for usage capture; the relayed bytes are unchanged, and logging can never
  raise into the request path.
- **Agent commits vanished from the patch.** Diff/`has_changes` compared against
  `HEAD`, so a harness that commits its own work (mini-swe-agent v2 does)
  produced an empty patch and an `INFRA_SANDBOX`/`HARNESS_CRASH`. Both now diff
  against the baseline commit recorded at provisioning.
- **The real API key was exported into the agent sandbox.** Now the sandbox only
  ever receives a placeholder; the gateway holds the credential.
- **Artifact-mode bundles reported cost without the transcript.** Cost and its
  receipts are now recorded once, before either verification branch, so every
  bundle can be audited.
- **Harness install assumed `python` and a writable system env.** Ubuntu
  Terminal-Bench images ship `python3` and are PEP 668 externally managed; the
  install now handles both.
- **A perfect two-task subset run exited 1.** The success check still hardcoded
  `passed == 1` from the single-task days.

### Added
- **Live model catalog** — `evalops models list --provider <name>` reads
  `GET /v1/models` from the provider (NVIDIA NIM, OpenRouter) and classifies
  what comes back: chat, coder, reasoning, fast. Non-chat models (guards,
  embeddings, parsers, reward models) are filtered out by default, and
  `--probe` sends one tiny request per model to see whether it still answers.
- **Multi-model suite sweeps** — a suite may name several models; each gets
  its own run over the same tasks and verifier, and the CLI prints the
  `evalops compare` command to pair them.
- **Per-test comparisons** — `evalops compare` now reads the verifier's own
  report (CTRF) out of the evidence bundle, so two models that both failed a
  task are compared test by test ("B improves", "both failed") instead of two
  identical FAILs. The models leaderboard shows the same detail.
- **Landing page + docs page in the generated site** — the site now ships a
  self-hosted, offline-capable front door (no video, no CDN, no external
  requests), the run dashboard behind it, and the project's own documentation
  rendered to HTML.
- **Provider conformance contract** — `evalops provider check` (and
  `evalops.provider_contract.run_contract`) verifies an execution provider
  before it is allowed near a scored run: fresh sandboxes, parent-directory
  writes, content-addressed tree hashes, path-preserving copy-out, idempotent
  destroy, and honest "missing means missing". Both shipped providers pass
  7/7; a deliberately leaky provider fails.
- **SSH execution provider** (`evalops/exec/ssh.py`) — run benchmark tasks on a
  remote machine over SSH. Reads `EVALOPS_SSH_HOST`, `EVALOPS_SSH_USER`,
  `EVALOPS_SSH_PORT`, `EVALOPS_SSH_KEY_FILE`, `EVALOPS_SSH_WORKDIR` from the
  environment. Each trial gets its own isolated directory on the remote host;
  resources (cpus/memory_mb) are recorded but not enforced (SSH has no cgroup
  interface). Registered as `--provider ssh` in the CLI.
- **Suite manifests** — `evalops suite validate|run SUITE.json`: tasks (local
  JSON and Terminal-Bench), harness, model, endpoint, budget, workers, and
  step bounds in one file. `validate` shows the plan and the credential source
  without spending anything; `run` health-gates every task, then runs it.
- **Bring your own key, safely** — the credential is read from the environment
  or a `.env` file (stdlib parser, no new dependency) and recorded only as a
  source label (`env:OPENROUTER_API_KEY`); it never reaches a manifest, report,
  or bundle.
- **Local multi-node** — `--workers N` (and `max_workers` in a suite) runs
  independent tasks in parallel. Trials of one task stay sequential, and the
  scheduler, sentinel, and budget stay on the main thread, so the semantics
  are unchanged. The event log is now thread-safe.
- **Capacity-aware admission** — a task is admitted only when the local node
  still has room for the `cpus`/`memory_mb` it declares; a task that asks for
  more than the machine has is excluded with the numbers in the reason, never
  run under-provisioned. The node plan is recorded in the run manifest.
- **`evalops compare RUN_A RUN_B`** — paired comparison with exclusions kept
  out of the win/loss arithmetic (`--json`, `--out`).
- **Bounded agent steps** — `--max-steps` (default 60) sent to mini-swe-agent as
  `agent.step_limit` and recorded in `RunConfig.harness_config`.
- **Patch-mode workspace seeding** — `Task.files` becomes `Recipe.seed_files`,
  materialized before setup and before the baseline commit, and part of the
  recipe identity.
- **`--timeout`** cap for agent wall-clock (Terminal-Bench tasks may declare 8 h).
- `tb-run` / `tb-health` accept repeated `--task-dir` plus `--limit N` to run a
  deterministic **subset** instead of a whole benchmark, with per-task health
  reports and a single aggregate verdict.
- Oracle adapter accepts per-task gold so one subset run can validate several
  tasks.
- mini-swe-agent v2 support: `MSWEA_CONFIGURED` (skips the interactive setup
  wizard that aborts without a TTY), `--exit-immediately` (v2 waits for another
  task after finishing), `mcp` install (litellm import), and a bounded harness
  retry (`MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT`).
- Tests: adapter invocation contract, credential boundary, gzip relay, subset
  selection, comparison pairing, workspace seeding, and a Docker regression test
  proving committed work stays in the patch.

### Site
- **The landing page now shows the product running.** A replayable live console
  moves through provision → health gate → agent → verifier → sealed bundle with
  real event-log language, a score ring, and a manifest digest. It is an honest
  replay of the `tb-nim` run (8/11 tests, FAIL), not a fabricated success.
- **The generated site is a product surface, not a table dump.** Dashboard KPIs,
  score trend, animated score bars, filterable runs/models/events, a run score
  ring, copyable digests, expandable audits, and a consistent type system.
- **Nested pages link correctly.** Run/event/artifact pages now resolve Models
  and Docs from `../../`, and the active nav state is explicit.
- **Still zero-network and dependency-free.** One inline script per page, no
  CDN, no video/WebGL, self-hosted fonts, reduced-motion respected.
- **Readability pass.** Body copy is 15.5–17px with capped line lengths, stronger
  contrast for secondary text, and fewer micro-labels. Footnote-style captions
  were removed or promoted into normal body text on every page.
- **Diagrams carry the mechanism, not decoration.** The run pipeline,
  four-plane architecture, and isolation boundary are HTML diagrams with
  legends, readable labels, and mobile stacking instead of scaled-down SVG text.
  The landing page's three mini-illustrations now show a real denominator,
  a restored-gold verifier boundary, and a manifest digest chain.

## 1.1.0 — 2026-10-20

Dashboard, real-task fidelity, and the first Terminal-Bench validation.

### Dashboard
- `evalops site` — dependency-free static dashboard generated from runs:
  aggregate KPIs, filterable run table, per-run score with denominator
  integrity, trial/verdict detail, exclusions, integrity signals, automation
  audit, full event log, and every evidence artifact (rendered + raw download).
- `evalops serve` — builds and serves the dashboard locally.
- `evalops demo` now generates the dashboard automatically.

### Real-task fidelity
- Declared `cpus` / `memory_mb` from Terminal-Bench `[environment]` are applied
  to agent and verifier containers.
- Gold solutions use Harbor's `/solution` mount convention (outside artifact
  trees); regression test added.
- `tb-health` samples gold twice by default to surface flaky tasks early.
- `docs/FINDINGS.md` — six findings from the first real benchmark run.

### Documentation
- README/architecture/limits updated; version 1.1.0.

### Tests
- 85 offline tests plus 3 Docker integration tests.

## 1.0.0 — 2026-10-20

First complete release: a trustworthy benchmark-ops engine for coding agents.

### Trust core
- Verifier isolation for patch-mode tasks: fresh sandbox, agent patch applied,
  gold test files restored *after* the patch, verdict computed there.
- Tamper forensics: modified **or deleted** protected files are detected and
  reported; the verdict is unaffected because restore happens regardless.
- Task health gates before any agent tokens are spent: reproducible
  environment (canonical tree hash), deterministic baseline, gold passes
  (flakiness sampled), untouched environment fails.
- Content-addressed evidence store with hash-chained run manifests and signed,
  portable bundles (`evalops verify` recomputes everything).

### Execution
- Execution-provider abstraction with two implementations:
  - `fake` — in-memory, faithful pipeline double for tests and the demo.
  - `docker` — real containers, git baseline, image builds from Dockerfiles,
    artifact copy-out/in, best-effort git with loud failures.
- Artifact verification mode for Terminal-Bench/Harbor tasks (separate
  verifier): declared artifacts copied into a fresh verifier image, `test.sh`
  run, `/logs/verifier/reward.txt` parsed.
- Terminal-Bench 2.x loader: `task.toml`, `environment/`, `tests/`, `solution/`;
  content-addressed image tags; shared-verifier tasks rejected explicitly.

### Orchestration
- Event-sourced trial state machine with legal-transition enforcement.
- Bounded, disclosed retries; rules-first failure taxonomy; exclusions always
  reported with a reason (denominator integrity).
- Budget kill-switch, task quarantine, and deterministic supervision with a
  typed capability lattice (no verb exists for mutating tasks or verifiers).
- Heartbeat digests and episode records; automation audit generated from the
  event log, not agent self-report.
- Proposal-only LLM supervisor: diagnosis suggestions (`ESCALATE`,
  `PROPOSE_RECIPE_PATCH`) validated against the capability lattice; forbidden
  verbs dropped; fails safe to no proposals when the model is unavailable.

### Surfaces
- CLI: `demo`, `health`, `run`, `tb-health`, `tb-run`, `verify`, `report`.
- Markdown, JSON, and self-contained HTML reports.
- OpenAI-compatible logging gateway (transcripts, usage, cost attribution,
  unknown-price flagging) for real harness runs.

### Packaging
- Python 3.11+ (3.12 recommended), zero runtime dependencies, uv-managed env.
- 80 offline tests plus 3 Docker integration tests (skipped without a daemon).
- Real Terminal-Bench task validated (`wal-recovery-ordering` v2.0.3): health
  gates + gold artifact verification (`reward=1`, 97/97 tests). Verifier
  flakiness in the task was surfaced, not retried away.

## 0.1.0 — 2026-10-16

- Phase 1–4 core: execution abstraction, verifier isolation, health gates,
  evidence store, gateway, orchestration, supervisor, CLI, 59 tests.
