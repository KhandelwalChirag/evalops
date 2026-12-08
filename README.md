# Benchy

**Hands-off benchmarking and evaluation for coding agents.** Connect a repository,
pick benchmarks and models, and get a reproducible, defensible result — locally,
with the evidence to prove it.

Benchy is the product. **evalops** remains the measurement kernel underneath it
(task/recipe/trial, verifier isolation, gateway, taxonomy, evidence hashes). The
product adds onboarding, planning, a durable queue, Guardian recovery, the live
API/web console, reports, and portable bundles.

![Benchy run console](docs/benchy/images/run-console.png)

---

## Why

Agent teams change prompts, models, tools, and scaffolding every week. They need
to know whether the change made the agent better, whether the environment or
verifier changed the answer, whether a failure was real, and whether they can
prove it to someone who does not trust them.

Benchy's answer is not a leaderboard. It is **private regression infrastructure**
built around four non-negotiables:

1. **The verifier is isolated.** It runs in a fresh sandbox, on declared
   artifacts or a patch, with gold material restored after the patch. An agent
   cannot edit its way to a pass.
2. **The denominator is honest.** Every exclusion has a class, a reason, and
   evidence. Infrastructure failures are never counted as model losses.
3. **A failure is a measurement only when it is reproducible.** Verifier repeats
   run on identical artifacts; disagreement becomes `VERIFIER_UNSTABLE` and is
   excluded, not scored.
4. **Cost is a measurement.** Every cost carries a status: `KNOWN`,
   `KNOWN_FREE` (explicitly zero), or `UNKNOWN`. Unknown is shown as
   **unknown**, never `$0.00` known. Token caps enforce a budget even without a
   price, and `benchy run preflight` estimates full vs subset cost first.

Agents propose. Deterministic gates, the scheduler, and typed recovery actions
dispose.

---

## Quickstart

Requires Python 3.11+ and `git`. Docker is recommended for isolated scored runs;
without Docker, set `BENCHY_RUNTIME=process` explicitly to run the fixture demo in
the non-isolated convenience runtime. No external service, database server, or
API key is required for the acceptance demo. Linux, WSL2, and macOS are
supported; native Windows is not (use WSL2; see
[`docs/LIMITATIONS.md`](docs/LIMITATIONS.md)).

One command from a checkout:

```bash
bash install.sh
```

It uses `uv` when available, then `pipx`, then a private virtualenv, and prints
the `benchy doctor` / `benchy up --open` commands plus the dashboard URL. It
never starts a long-running server. Once the repository is public, the same
script can be fetched and piped to bash.

```bash
benchy doctor               # Python, Docker, port, home, model checks
benchy up --open            # API + worker + web at http://127.0.0.1:8787
```

`benchy up` prints `Dashboard: http://127.0.0.1:8787/` before it serves; add
`--open` to launch it. `benchy dashboard` prints the same URL without starting a
server, and `--json` is available for scripts. If the default port is busy, use
`benchy up --port 8800 --open`. If you bind to `0.0.0.0` (or another wildcard
address), the advertised dashboard URL stays on loopback; set
`BENCHY_PUBLIC_URL` when the console is behind a proxy.

### Install → up → guided setup → verified evidence

![Guided setup: review, async onboarding phases, completed run, verified evidence](docs/benchy/images/guided-setup-flow.gif)

1. Open the dashboard and press **Start evaluation** (or go to `#/setup`).
2. Choose a repository (`fixture://demo-harness` is built in, or a real HTTPS
   URL / local path and commit), one or more benchmarks, full or an explicit
   subset.
3. Choose a model and provider. Existing endpoint keys are shown only as
   present/absent; a pasted key is written to a local `0600` secret file and is
   never rendered back.
4. Choose an assistant harness (Claude Code, Codex, OpenCode, or built-in). The
   assistant helps with environment setup and diagnoses issues; the repository
   harness discovered by onboarding is still the executable under measurement.
5. Review the immutable task set, trials, verifier repeats, budget, and the
   concurrency decision, then press **Start evaluation**.

Start is **asynchronous**. The API returns immediately with a durable setup job;
the page polls server phases instead of holding an HTTP request open:

```text
resolving → cloning → gates → freeze → plan → queued → run
```

The phase history survives an API/worker restart. A reload resumes the same
session. While the job is queued or running you can cancel; cancellation is
cooperative at phase boundaries. A failed or cancelled setup can be retried with
its saved inputs. The run page then streams live state over SSE.

Concurrency is resolved from `/api/v1/system/capacity` unless you set it:

- `recommended` — you left it blank, so the capacity recommendation was used;
- `explicit` — you set a value; it always wins and is never rewritten;
- `default` — no recommendation fits (for example Docker is required but down).

The reason names the limiting resource. Starting a setup never changes the
worker's `max_workers`; that is a separate, explicitly confirmed action.

When the run finishes, the **Report** and **Evidence** tabs show the denominator,
exclusions, verifier repeats, cost truth, recovery audit, bundle digest, and
artifact hashes. Verify the same bundle offline:

```bash
benchy verify "${BENCHY_HOME:-$HOME/.benchy}/runs/<run_id>/bundle"
# or, for the committed real example:
benchy verify docs/example-run/cargo-flight-dispatch-canary --json
```

The deterministic acceptance demo is still the fastest proof that the install
works:

```bash
# fixture repo → onboarding gates → 2 tasks → planted OOM recovery →
# verifier repeats → report → portable evidence → verification
benchy demo
```

It exits `0` only if the bundle verifies.

Developer install from a checkout:

```bash
uv venv --python 3.12
uv pip install -e ".[dev]"
uv run benchy demo
```

A full newcomer walkthrough, including the CLI-only path and troubleshooting, is
in [`docs/QUICKSTART.md`](docs/QUICKSTART.md). The install, API, guided-setup,
run, verification, and cleanup commands were exercised on a clean temporary home;
the command/result table and remaining gaps are in
[`docs/DOCS-VERIFICATION.md`](docs/DOCS-VERIFICATION.md).

> **Runtime note.** `BENCHY_RUNTIME=auto` uses Docker when the daemon is reachable
> and otherwise a local process sandbox. The run report always labels which
> runtime was used. Local process mode is a convenience runtime, **not a security
> boundary**; Docker mode is the isolated runtime. Docker is available in this
> workspace: the fixture demo has been validated in Docker mode. The profile
> keeps `no-new-privileges`, pids/memory/CPU limits, no host mounts/socket and
> metadata pinning, with only the narrow capabilities needed for staged files
> and package installers (`DAC_OVERRIDE`, `CHOWN`, `FOWNER`, `SETUID`, `SETGID`).

---

## The demo scenario (AC-1 … AC-12)

`benchy demo` and the web demo execute the same path:

1. Start locally; a default project and built-in catalog are created.
2. Resolve the fixture harness repo to a 40-hex commit and scan it.
3. A bounded onboarding agent proposes a headless manifest; nine required gates
   run (clone, install, reproducible build, headless boot, one task, gateway
   transcript, clean exit, no task mutation, resources).
4. Freeze the manifest.
5. Plan two Terminal-Bench-style tasks, one model, two verifier repeats.
6. Run each trial in a fresh group, through a per-trial model gateway.
7. A planted OOM kills the first attempt; Guardian classifies `INFRA_SANDBOX`,
   records a `RESTART_TRIAL` action, and retries in a fresh sandbox.
8. Both trials pass reproducibly; cost and tokens are recorded.
9. The run exports a content-addressed bundle with report, events, verification,
   and artifacts.
10. `benchy verify <bundle>` recomputes the manifest digest and every artifact
    hash without the API or the original database.

Each acceptance test in [16-mvp-acceptance.md](docs/benchy/16-mvp-acceptance.md)
maps to an executable test; see
[20-implementation.md](docs/benchy/20-implementation.md).

---

## The web control surface

| | |
|---|---|
| ![Home](docs/benchy/images/home.png) | ![Guided setup](docs/benchy/images/guided-setup-review.png) |
| **Home** — the promise, live trust strip, recent runs, demo. | **Guided setup** — repository, benchmark, model, assistant, review, proven task rows, and concurrency provenance. |
| ![Run console](docs/benchy/images/guided-run.png) | ![Evidence](docs/benchy/images/guided-evidence.png) |
| **Run console** — status, score, exclusions, retries, spend, Guardian/issues, system health, live tabs. | **Evidence** — bundle verification, digest, content-addressed artifacts, and hashes. |

The SPA is served by the API and uses only `/api/v1`. It has no build step and no
runtime dependency; the source is [`benchy/web`](benchy/web). It includes:

- onboarding wizard with gate checklist and report;
- live run console: KPI strip, trial grid, event timeline, SSE live terminal;
- trial drawer: overview, terminal, transcript, verifier repeats, files, events,
  recovery/attempts/checkpoints;
- evidence viewer with hashes, downloads, and bundle verification;
- markdown/JSON/HTML report;
- paired run comparison with unpaired tasks called out;
- benchmark, model, harness, agent, and settings pages;
- keyboard escape/overlay behavior, responsive layout, reduced-motion support.

---

## CLI

```text
benchy up [--open]                 # API + worker + web; prints the dashboard URL
benchy dashboard [--open] [--json] # print/open the live dashboard URL
benchy doctor [--json]             # first-run prerequisite checks
benchy clean --dry-run [--json]    # inspect retention; never deletes
benchy clean --yes                 # remove stale runs/artifacts/images/containers
benchy demo                       # full acceptance demo
benchy init                       # initialise local state and built-ins
benchy verify BUNDLE              # verify offline, without the API or DB
benchy health                     # API health

benchy run start --harness ID --benchmark ID --tasks a,b --model MODEL [--wait]
benchy run preflight --benchmark ID --tasks a,b --model MODEL
benchy run watch RUN
benchy run list / show / report / verify / pause / resume / cancel / retry
benchy ci RUN                     # strict CI exit code

benchy harness scan --repo URL [--commit SHA] [--freeze]
benchy harness list / show / freeze
benchy benchmarks list / register / health
benchy models list / probe / preflight / endpoint
benchy agents list
benchy settings
```

Every data command supports `--json`. Exit codes are stable: `0` success, `1`
failed measurement or failed verification, `2` usage/API error, `3` infrastructure
error, `4` reachable but not healthy (`benchy health` got an answer that was not
`status: "ok"`) or a refused handoff (`benchy handoff evaluate` printed a
`BLOCKED`/`UNSUPPORTED` verdict). `benchy ci` returns nonzero if any scored trial
failed, anything was excluded, evidence is missing, or the bundle does not verify.

---

## What is in the box

```text
benchy/
  api.py            FastAPI control plane, SSE, problem+json, static web
  domain.py         projects, sources, benchmarks, tasks, runs, trials, actions, agents
  states.py         one validated state machine per entity
  store.py          SQLite (WAL) repositories, event store, queue, leases, idempotency
  planner.py        deterministic task subset, cost/time/capacity plan
  run_service.py    create → plan → start → pause/resume/cancel/retry → finalize
  worker.py         durable claim/heartbeat/lease/fencing loop and startup recovery
  executor.py       one trial: fresh group → gateway → collect → verifier repeats
  guardian.py       deterministic signals, recovery audit, proposal-only diagnosis hook
  health.py         reproducible env, gold passes repeatedly, untouched env fails
  verification.py   isolated verifier, repeats, disagreement exclusion
  gateway.py        per-trial OpenAI-compatible proxy, transcripts, cost, token caps
  onboarding/       scanner, typed-tool agent, nine deterministic gates, freeze
  benchmarks.py     Terminal-Bench-style, patch-mode, custom suite loaders
  report.py         projections, Markdown/JSON/HTML, portable bundle + offline verify
  cli.py            product CLI
  web/              dependency-free SPA (no build step)
  fixtures/         demo harness (a real subprocess agent) and fixture material
```

The `evalops/` package underneath supplies the hardened primitives: canonical
hashing, sandbox contracts, the existing Docker provider, pricing helpers, and
the original benchmark harness adapters.

### Runtime modes

| Mode | `BENCHY_RUNTIME` | Behavior |
|---|---|---|
| Auto (default) | `auto` | Docker if reachable, otherwise local process for execution. Harness onboarding gates fail closed unless Docker is available or `BENCHY_RUNTIME=process` is explicitly set. Labeled in the report. |
| Docker | `docker` | Isolation profile: no host mounts/socket, `--cap-drop ALL`, `no-new-privileges`, pids/memory/CPU limits, metadata hosts pinned. Verifier containers are `--network none`; the agent container needs a route to the per-trial gateway. Agent destination filtering is **modeled** (policy-checked/audited), not host iptables/NAT. |
| Process | `process` | Local subprocess with sanitized env and `ulimit`; **not a security boundary**. |
| Simulated | `simulated` | Deterministic fault-injection path for tests; still uses the real verifier commands and gateway. |

### Egress enforcement (what is real, what is modeled)

This distinction is deliberate and disclosed in every run report's `security`
block:

- **Verifier containers:** `--network none`. No interface, no route, no
  gateway — kernel-isolated.
- **Docker agent containers:** dedicated `benchy-egress` bridge, controlled
  DNS, cloud-metadata hosts pinned to loopback, private CIDRs denied, no host
  mounts/socket, dropped capabilities. **Destination filtering for routed
  traffic is modeled by the policy checker and audited as `policy.denied`; host
  iptables/NAT enforcement is not installed** (the `HostNatAdapter` seam is the
  Phase 2 follow-up). An agent with a route can still reach an arbitrary
  routable destination.
- **Local process runtime:** shares the host network; it is not an egress or
  isolation boundary.

### Credentials

Endpoints store a **reference**, never a key:
`env://OPENROUTER_API_KEY`, `secret://…`, `secret-file://…`, or
`keyring://service/username`. A local `.env` next to the working directory or in
`BENCHY_HOME` may name the variable. The gateway owns the real value; the
harness receives `benchy-gateway`. Keys never enter a sandbox, event, report, or
evidence bundle, and the bundle verifier scans for configured values. Local
files are `0600` under a `0700` directory; the optional OS keyring fails
honestly when it is unavailable. See [`docs/KEY-STORAGE.md`](docs/KEY-STORAGE.md).

### Storage and evidence signing (opt-in, local by default)

- Default: SQLite WAL + filesystem artifacts under `BENCHY_HOME`, unsigned
  bundles. Unsigned v1 bundles keep verifying.
- `BENCHY_DATABASE_URL=postgres://…` and `BENCHY_ARTIFACT_S3=s3://bucket/prefix`
  select the configured adapters; without the `psycopg`/`boto3` driver they
  raise honestly instead of pretending to connect. Explicit
  `BENCHY_DATABASE_BACKEND` / `BENCHY_ARTIFACT_BACKEND` overrides are honoured.
- Setting `BENCHY_SIGNING_HMAC_KEY` signs exported bundles (`signature.json`)
  and writes a CycloneDX-lite `sbom.json`; `BENCHY_SIGNING_SBOM=0` skips the
  SBOM, and `BENCHY_SIGNING_ENABLED=0` disables signing. `benchy verify`
  checks an existing signature sidecar when the same key is configured and
  reports `unverified` — never a fake pass — when it is not.

---

## Trust guarantees, and where they are enforced

| Guarantee | Mechanism | Test |
|---|---|---|
| Verifier isolation / gold restore | fresh verifier group; verifier files written after patch | `test_benchy_execution.py::test_verifier_isolation_restores_gold_after_patch` |
| Denominator integrity | `Trial.excluded`, failure class, reason, evidence; report projection | `test_benchy_execution.py` flaky-verifier tests |
| Verifier repeatability | `verification.repeats`, confidence `n/m PASS`, `VERIFIER_UNSTABLE` | `test_benchy_execution.py`, `test_benchy_evidence.py` |
| Cost truth | `cost_status` (`KNOWN` / `KNOWN_FREE` / `UNKNOWN`), `unknown_price_calls`, token caps, preflight estimates | `test_benchy_cost.py` |
| Bounded recovery | lease/fence, retry budget, typed actions, OOM test | `test_benchy_worker.py`, `test_benchy_e2e.py` |
| No silent exclusions after recovery | lease expiry, worker restart, and node preempt write exclusion evidence, honour `retries.max_infra`, and record outcomes in `recovery_audit` | `test_benchy_recovery.py` |
| No duplicate completed trials | terminal trial is the resume unit; deterministic ids | `test_benchy_worker.py` |
| Evidence tamper detection | manifest digest + artifact hashes + root report hashes | `test_benchy_evidence.py` |
| No secrets in sandbox/bundle | sanitized process env, gateway placeholder, bundle secret scan | `test_benchy_security.py`, `test_benchy_evidence.py` |
| Control-plane auth, limits, CSRF | opt-in token; per-client bucket; origin + signed double-submit guard; hardening headers | `test_benchy_auth.py` |
| Keys stay references | `env://`/`secret-file://`/`keyring://`; raw key rejected; `0600` files; redacted logs | `test_benchy_security.py`, `test_benchy_setup.py` |
| No telemetry by default | OTel off unless enabled; no analytics in the SPA | `test_benchy_security.py` |
| Dependencies pinned and audited | exact versions + sha256 in `uv.lock`; offline audit + `pip-audit` hand-off | `test_benchy_dependencies.py` |
| Agent cannot mutate measurement | typed tool allowlist; no write/test/verifier/gold verbs | `test_benchy_onboarding.py` |
| Checkpoints fail closed | digest/hash compatibility; reject and restart clean | `test_benchy_worker.py::test_corrupt_checkpoint…` |
| Egress posture is disclosed | verifier `--network none`; Docker agent metadata pinning is real, destination filtering is modeled and audited | `test_benchy_egress.py`, report `security` block |
| Task health before scoring | reproducible env, gold 3×, untouched fails | `test_benchy_health.py` |

---

## What this is not

Short version; the full list with evidence is in
[`docs/LIMITATIONS.md`](docs/LIMITATIONS.md).

- **Not a hosted SaaS.** There is no hosted execution, account, billing, or
  multi-tenancy. It is one local API + worker + web console, and Postgres/S3/
  OIDC are adapter seams, not live cloud claims.
- **Not a mid-trial resume system.** A retried or preempted trial restarts from a
  clean environment. Checkpoints are evidence and restorable snapshots, not a
  continuation of the agent's session.
- **Not multi-container.** Single-container tasks only; `docker-compose` /
  multi-service benchmark tasks are rejected or triaged out.
- **Not a native Windows app.** WSL2 is the supported Windows path. The process
  runtime is a convenience runtime, not an isolation boundary.
- **Not a public leaderboard.** Comparisons are local and paired; there is no
  leaderboard hosting and no significance claim without enough trials.
- **Not proof of model quality yet.** The demo and harness matrix use the
  deterministic fixture model. The real-model canary is a FAIL with zero
  exclusions and a verified bundle; there is no real agent PASS yet.

## Testing

```bash
uv run pytest -q
```

Current suite: run in CI on Python 3.11, 3.12, and 3.13; the CI run is the
authoritative count. The release gate — full suite, Docker integration, real
browser E2E, install matrix, upgrade/migration, performance smoke, and
accessibility smoke — is documented in
[`docs/LAUNCH-TEST-GATE.md`](docs/LAUNCH-TEST-GATE.md). Run the fast local gates
with:

```bash
make launch-gate
```

The Benchy acceptance suite lives in
[`tests/benchy`](tests/benchy) and covers contracts, state machines, queue/leases,
planner, onboarding tools and gates, health, execution, verifier isolation,
recovery, evidence, security, API/SSE, CLI, and the full demo end to end. The
launch gate lives in [`tests/launch`](tests/launch).

Security baseline checks (auth/rate-limit/CSRF, key storage, log redaction,
verifier `--network none`, no telemetry, pinned lockfile):

```bash
uv run pytest tests/benchy/test_benchy_auth.py \
  tests/benchy/test_benchy_security.py \
  tests/benchy/test_benchy_egress.py \
  tests/benchy/test_benchy_dependencies.py -q
uv run python scripts/security_audit.py          # offline lockfile audit
```

The disclosure path is in [`SECURITY.md`](SECURITY.md).

---

## Deploying

Local mode is the target for v1:

- SQLite WAL + filesystem artifacts under `BENCHY_HOME` (default `~/.benchy`);
- one API process and one worker (`benchy up` supervises both);
- API binds loopback by default. Local-open is the default (single user) and
  no token is required on loopback. For anything beyond loopback, set
  `BENCHY_AUTH_TOKEN` and terminate TLS at a reverse proxy; the API also has a
  per-client rate limit, CSRF guards for cookie sessions, and browser hardening
  headers. See [`SECURITY.md`](SECURITY.md) and
  [`docs/TLS-REVERSE-PROXY.md`](docs/TLS-REVERSE-PROXY.md). Do not expose the
  unauthenticated default to an untrusted network. Postgres, S3, OIDC/GitHub
  OAuth, multi-tenancy, and remote providers are the documented v1.1/v2 work.

Remote compute providers (Modal/Nebius/SSH) and Postgres/S3 are behind the same
interfaces but are not part of this v1 delivery.

---

## Documentation

The complete product corpus is in [`docs/benchy/`](docs/benchy/README.md), starting
with the [product brief](docs/benchy/00-product-brief.md) and
[MVP acceptance](docs/benchy/16-mvp-acceptance.md). Start a new install with
[`docs/QUICKSTART.md`](docs/QUICKSTART.md); the guided setup API is documented in
[`docs/benchy/setup-api.md`](docs/benchy/setup-api.md) and assistant incidents
(including the proposal-only approval flow) in
[`docs/benchy/assistant-incidents.md`](docs/benchy/assistant-incidents.md).

A real example report is [`docs/EXAMPLE-REPORT.md`](docs/EXAMPLE-REPORT.md); the
launch narrative with only verified claims is
[`docs/LAUNCH-POST.md`](docs/LAUNCH-POST.md); known boundaries are
[`docs/LIMITATIONS.md`](docs/LIMITATIONS.md); and the exact command verification
record is [`docs/DOCS-VERIFICATION.md`](docs/DOCS-VERIFICATION.md).

The implementation map and honest deviations are in
[20-implementation.md](docs/benchy/20-implementation.md). Retention rules, disk
thresholds, and the exact list of what `benchy clean` never deletes are in
[`docs/RETENTION.md`](docs/RETENTION.md). Quantified benchmark and harness status
is in [`docs/BENCHMARK-TRIAGE.md`](docs/BENCHMARK-TRIAGE.md) and
[`docs/HARNESS-MATRIX.md`](docs/HARNESS-MATRIX.md). For a session handoff and
prioritized next steps, see [`HANDOFF.md`](HANDOFF.md).

The original evalops engineering log and trust notes remain in
[`docs/TRUST.md`](docs/TRUST.md), [`docs/LIMITS.md`](docs/LIMITS.md),
[`docs/FINDINGS.md`](docs/FINDINGS.md), and
[`docs/HARNESS-PORTABILITY.md`](docs/HARNESS-PORTABILITY.md). Operator security
runbooks: [`SECURITY.md`](SECURITY.md),
[`docs/TLS-REVERSE-PROXY.md`](docs/TLS-REVERSE-PROXY.md), and
[`docs/KEY-STORAGE.md`](docs/KEY-STORAGE.md).

Operations: [`docs/RECOVERY.md`](docs/RECOVERY.md) is the runbook for worker
crash/restart, lease expiry, node preemption, run recovery, and checking that a
restart produced no silent exclusions.

## License

MIT.
