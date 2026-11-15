# OSS launch backlog — 2026-11-14

This is the working ticket list for the **local-first OSS launch**. It covers
what is not built, what exists but is not proven, and what must be tested before
the repository and installer are public.

Rules:

- Work one ticket at a time. Do not mark a ticket done without test evidence.
- Every ticket must update the relevant doc and add a regression test where the
  behavior can regress.
- Deferred tickets are explicit. Do not silently drop them.
- The public website is not a substitute for product proof.

Status: `READY` · `IN PROGRESS` · `BLOCKED` · `DONE` · `DEFERRED`

---

## 1. Definition of done for the OSS launch

A new user can:

1. Install Benchy with one documented command on Linux/WSL or macOS.
2. Open a live dashboard URL without reading source code.
3. Connect a real repository, choose benchmark(s), model/provider, API key, and
   full-vs-subset.
4. Choose an assistant harness (Claude Code, Codex, OpenCode, or built-in).
5. Start the run without an HTTP timeout or lost UI state.
6. Watch a digestible live dashboard: status, progress, trials, cost, ETA,
   exclusions, retries, Guardian/issues, and evidence.
7. Get a real 12-task benchmark run with **0 infrastructure exclusions** and a
   verified bundle.
8. Point to at least one **real coding-agent PASS**, not only a fixture pass.
9. Ask the selected assistant to diagnose a failure and approve a repair from
   the UI, with an audit trail.
10. Trust the result: reproducible inputs, visible denominator, offline evidence
    verification, and no fake claims.

---

## 2. Completed baseline

- [x] **T1** dashboard URL, `benchy up` banner/`--open`, `benchy doctor` — `aed699f`
- [x] **T2** guided setup API, sessions, local 0600 keys, OpenAPI/TS — `503c055`
- [x] **T3** guided setup UI, command center, live run dashboard — `3d1d347`
- [x] **T4** assistant-driven environment setup + gate repair — `b2deb87`
- [x] **T5** derived harness images + task-aware timeouts — `f0842f3`
- [x] **T6** system health/issues/capacity API — `e7ab2be`
- [x] **T7** proposal-only assistant incident copilot backend — `f3a7338`
- [x] Full suite at this baseline: **568 passed, 1 skipped**
- [x] Guided fixture E2E: repo → wizard → run → **2/2, 0 excluded**, verified bundle
- [x] One-command local installer: `bash install.sh`

### 2026-11-16 P0 execution pass

Completed and verified on `master` (see per-ticket status lines for merge hashes and evidence):

- **DONE:** OSS-001, OSS-002, OSS-003, OSS-005, OSS-006, OSS-007, OSS-010 (local prep), OSS-011, OSS-012, OSS-013, OSS-014, OSS-015, OSS-016, OSS-017, OSS-018, OSS-019, OSS-020.
- **BLOCKED:** OSS-004 (no real PASS; free NIM model is the binding constraint, 0 infra exclusions), OSS-008/OSS-009 (launch decision: package name/domain/visibility).
- **Final gates on `master`:** `pytest -q` **858 passed, 2 skipped**; Docker integration **8 passed**; launch gate **23 passed, 1 skipped** (no local Playwright); dependency lock gate **9 passed**.
- **Remaining before public launch:** OSS-004 real PASS, OSS-008/009 decisions + publish/tag, signing decision.

### Current proof, not launch proof

- Guided fixture E2E: **2/2, 0 excluded**, verified bundle, headless browser.
- Real NIM canary (`cargo-flight-dispatch`): **1 attempted, 1 scored, 0 excluded**,
  27 calls, 419s, **FAIL** (11/40 verifier checks), bundle verified.
- 12-task subset health: **6 healthy / 6 broken**.
- No real agent PASS yet.
- Full suite: **568 passed, 1 skipped**.

---

## 3. Present but not proven / not present

| Area | Present | Proven | Gap |
|---|---|---|---|
| Local install | `install.sh` | uv-tool path | clean macOS/Linux/WSL matrix, remote one-liner, upgrade/uninstall |
| Dashboard | T3 console | headless Chrome smoke | browser matrix, accessibility, large-run performance |
| Guided setup | T2/T3 | fixture repo | async start, draft edit/cancel, real repo with long gates |
| Assistant setup | T4 | deterministic/fake tests | live OpenCode/Claude/Codex runs on real repos |
| Assistant ops | T7 | fake tests + deterministic fallback | UI integration, live assistant, approve-action flow |
| Benchmark proof | 12-task suite | 6 healthy | 6 broken tasks, first real PASS |
| Harness portability | T5 | manual no-git image smoke | full Docker trial E2E for mini-swe-agent/Aider/OpenCode |
| Auto-scaling | T6 capacity API | API | apply to new runs, worker scale, UI controls |
| Notifications | none | — | run finished/failed alerts, webhook/desktop |
| Auth/security | token seam | local-open tests | TLS/reverse-proxy runbook, keyring, dependency audit |
| Evidence/signing | bundle verify | fixture + real FAIL | signing/SBOM, keyless release artifacts |
| Storage/observability | seams | no live Postgres/S3/OTel | live cloud adapters |
| Community/OSS | none | — | public repo, secret scan, templates, release, launch post |
| Multi-container | unsupported | — | decide or document as unsupported |
| Mid-trial resume | unsupported | — | issue #24; fix or document |

---

## 4. P0 — launch blockers

### OSS-001 — Async guided setup start
Status: `DONE` · merge `4536445` · evidence: async setup 9 + setup/API/web/worker/store 48 passed post-merge (1 load-sensitive drain flake, passes 10/10 isolated). 202 + durable `setup_jobs`, phases, cancel/retry/reload resume, idempotent start. · Depends: T2/T3

`POST /api/v1/setup/sessions/{id}:start` is synchronous and can exceed the
client timeout during clone + gates + freeze + plan.

- Return `202` with a durable job/session phase.
- Run onboarding/planning in the background worker.
- Expose phases: resolving → cloning → gates → freeze → plan → queued.
- Poll/SSE progress; support cancel and retry.
- UI must resume after reload.
- Test with a deliberately slow fake onboarding path and a real fixture.

Acceptance: a setup taking >5 minutes never produces a client timeout and the UI
shows honest phases.

### OSS-002 — Setup session lifecycle
Status: `DONE` · merge `4e60300` · evidence: lifecycle 17 + post-merge lifecycle/async/setup/concurrency/API/store/worker/web 86 passed. In-place edit, duplicate, idempotent delete with reference-counted secrets, retry/cancel, audit stream, UI controls; PATCH unified with concurrency edits. · Depends: OSS-001

- Edit a draft session without recreating it.
- Duplicate a session.
- Delete a draft/failed session.
- Retry a failed start with the saved inputs.
- Cancel an in-progress setup.
- Preserve idempotency and audit events.
- UI controls + API tests.

### OSS-003 — Assistant incident UI + approve flow
Status: `DONE` · merge `2b5edc4` · evidence: `test_benchy_incident_ui.py` 10 + assistant/API/web/store 29 = 39 passed post-merge. Ask-assistant on run/trial/issue, proposal-only approve/reject with recorded actor, safe trace viewer. · Depends: T3/T7

- “Ask assistant” on failed run, trial, and issue.
- Render diagnosis, evidence, confidence, recommended actions.
- “Approve action” uses the existing run-actions API.
- Show `proposal_only`, never auto-execute, and record who approved.
- Add a trace viewer for the incident.

Acceptance: a user can debug and approve a repair without a terminal.

### OSS-004 — Real 12-task benchmark + first PASS
Status: `BLOCKED` on model quality (open since 2026-11-16) · platform fixes merged in `64a61d0` · evidence: 5 real scored trials on 4 healthy tasks (mini-swe-agent 2.4.6, NIM `nemotron-3-ultra-550b-a55b`), **0 infrastructure exclusions**, 6 bundles independently verified; all trials `MODEL_FAIL`, no PASS. Photonic hit its 1800 s bound and is not scored. Unblock needs a stronger/paid model or longer per-trial/step budget. Report: `docs/benchmark-runs/terminal-bench-12-smoke-2026-11-16.md`.

- Run the 12-task `terminal-bench-12-smoke` subset on the healthy tasks.
- Use the derived harness image and task-aware timeout.
- Target **one real agent PASS** on a healthy task.
- 0 infrastructure exclusions; verified bundle; published report.
- If 12 healthy tasks cannot be assembled, document the blocker instead of
  relabeling fixture results.

### OSS-005 — Triage the six broken benchmark tasks
Status: `DONE` · merge `ddcfc8e` · evidence: 6/6 classified; 5 fixed and 3/3 gold PASS, `payments-pipeline-fix` excluded as unsupported multi-container and replaced by `session-window-debug` (3/3 PASS); post-merge health/portability/jobs 45 passed + TB loader 8 passed. Triage in `docs/BENCHMARK-TRIAGE.md`, provenance `docs/benchmark-provenance/terminal-bench-12-smoke.json`.

Current broken: `layout-config-recreation2`, `payments-pipeline-fix`,
`pretrain-shard-corruption`, `risk-scorer-replay`, `vf2-speedup-networkx`,
`vpp-loss-divergence`.

For each:
- classify the failure: gold, verifier, resource, binary artifact, image, task
  contract, or unsupported feature;
- fix the integration or replace the task with a healthy one;
- run health at 3/3 gold repeats;
- record the outcome in the benchmark provenance.

### OSS-006 — Real harness E2E matrix
Status: `DONE` · merge `4e09290` · evidence: 3/3 real PASS (mini-swe-agent 2.4.6 no-git, Aider 0.86.2, OpenCode 1.19.5), all bundles re-verified independently (`0ff8d634…`, `65011a3c…`, `1a209267…`); harness-matrix/portability/onboarding 50 passed. `scripts/harness_matrix.py`, `docs/HARNESS-MATRIX.md`, nightly CI job. · Depends: T5

- mini-swe-agent on a minimal image without git (derived image path).
- Aider source/tag install and headless run.
- OpenCode pinned version and headless run.
- At least one real PASS; every run produces a verified bundle.
- Record harness/benchmark compatibility and known failures.
- Add a repeatable integration command and nightly CI job.

### OSS-007 — Live assistant setup on real repos
Status: `DONE` · merge `b8c3a10` · evidence: post-merge setup-assistant/onboarding/setup/API/web/CLI 74 passed. Live OpenCode 2.3.0 on mini-swe-agent and Aider: 2/2 successes (2/4 including pre-hardening timeouts), all 9 gates pass, 0 repairs; Claude Code/Codex not installed, unavailable-state tested deterministically. Isolation/pinning/timeouts + `docs/benchy/assistant-setup.md`. · Depends: T4

- Test OpenCode (installed) against 2 real OSS repos.
- Test Claude Code and Codex adapters when installed.
- Verify CLI auth/home isolation, version pinning, and timeout behavior.
- Compare assistant proposal vs deterministic fallback.
- Record success rate and gate-repair iterations.
- Add a safe “assistant unavailable” UX.

### OSS-008 — Public install and release path
Status: `BLOCKED` on repository visibility/package name

- Publish a wheel/sdist or a public Git install URL.
- Make the remote one-liner work:
  `curl -fsSL <url>/install.sh | bash`
- Test clean install on Ubuntu/WSL, macOS, Python 3.11/3.12/3.13.
- Test upgrade from v2.0.0 and uninstall.
- Verify `benchy doctor` and `benchy up --open` on a blank machine.
- Decide package name: keep `evalops` or publish a `benchy` meta-package.

### OSS-009 — Public repository, site, and GitHub CTA
Status: `BLOCKED` on launch decision

- Full git-history secret scan and rotation.
- Public README/CONTRIBUTING/SECURITY/CODE_OF_CONDUCT.
- Issue/PR templates and support policy.
- Deploy `website/` to the chosen domain.
- Turn on GitHub CTA and verify all public links.
- Remove or archive the legacy `site/` content.
- Add launch status/known limitations to the site.

### OSS-010 — Release v2.1.0
Status: `DONE` for locally verifiable release prep; tag/publish `BLOCKED` on OSS-008/009 · merge `7bc6119` · evidence: version 2.1.0 across pyproject/package/OpenAPI/lock; wheel+sdist built, hashes in `docs/release/2.1.0/SHA256SUMS` (both `sha256sum -c` OK), CycloneDX SBOM, `docs/RELEASE-2.1.0.md`; clean-venv install from wheel and sdist verified (`benchy 2.1.0`, doctor ok). Final master gates: **858 passed, 2 skipped**; Docker **8 passed**; launch **23 passed, 1 skipped**. Not done: git tag, public release notes, publication, signing (blocked on OSS-008/009). No real agent PASS (OSS-004).

- `pyproject` version bump and changelog.
- CI green on the release commit, including Docker/nightly.
- Wheel/sdist, checksums, SBOM, optional signing.
- Tag `v2.1.0`; publish release notes.
- Verify install from the release artifact (not the working tree).

### OSS-011 — Security baseline
Status: `DONE` · merge `334eeb3` · evidence: security slice 80 passed pre-merge; post-merge security/egress/API/setup/web 73 passed; Docker verifier network-none 1 passed; offline lockfile audit ok. CI `security` job; `SECURITY.md`, `docs/TLS-REVERSE-PROXY.md`, `docs/KEY-STORAGE.md`. Gaps: live pip-audit, single shared token, per-process rate limit state.

- Dependency audit and pinned lockfile.
- Auth/rate-limit/CSRF tests; TLS/reverse-proxy runbook.
- API-key storage review; keyring/OS secret store option.
- Egress disclosure/limits review; verifier network-none test.
- Security policy and vulnerability disclosure path.
- No telemetry by default; log redaction tests.

### OSS-012 — Launch test gate
Status: `DONE` · merge `477a56f` · evidence: `tests/launch` 23 passed/1 skipped; post-merge targeted 50 passed/1 skipped; Docker integration 7 passed; runbook `docs/LAUNCH-TEST-GATE.md`. Remaining CI-only cells: browser E2E (no local Playwright), macOS/3.11/3.13 installs.

- Full suite in CI.
- Docker integration suite in CI.
- Real browser E2E: guided setup → run → evidence.
- Install matrix (Linux/WSL/macOS).
- Upgrade/migration test.
- Performance smoke: dashboard with 50+ runs/trials.
- Accessibility smoke: keyboard, focus, labels, reduced motion.

### OSS-013 — Auto-concurrency for new runs
Status: `DONE` · merge `a1b4d0e` · evidence: auto-concurrency 18 + post-merge setup/async/API/web/system-health 56 passed (tests adapted to async start). `benchy/concurrency.py`, provenance `recommended|explicit|default`, immutable sealed spec, `capacity:apply` needs confirmation. · Depends: T6

- Use `/system/capacity` recommendation when the user does not set concurrency.
- Show the recommendation and reason in review.
- Never change a running plan or explicit user choice.
- Apply worker concurrency only with explicit confirmation.
- Test capacity edge cases: no Docker, low memory, one CPU.

### OSS-014 — Benchmark registration/health job
Status: `DONE` · merge `6099184` · evidence: new benchmark-jobs 13 + post-merge jobs/health/contracts/API/CLI/web 55 passed. Async phases/SSE, Terminal-Bench license propagation fixed, image reuse/rebuild + local/private tag policies. · Depends: T2/T6

- Make benchmark registration and health async with progress.
- Fix Terminal-Bench license propagation (`check-benchmark-license` bug).
- Show gate/task-health failures in the UI.
- Cache/visibility controls for built images.
- Test registration/health with 12 tasks and a slow image build.

### OSS-015 — Model entitlement and latency preflight
Status: `DONE` · merge `a3d85c5` · evidence: preflight 19 + post-merge preflight/cost/CLI/API/store 54 passed. `benchy/model_preflight.py`, `POST /api/v1/models:preflight`, `benchy models preflight`; full runs (>=12 tasks) refused on failed preflight.

- Probe provider `/models` and actual chat completion before run.
- Record entitlement failures (404/401/403) honestly.
- Probe TTFT/TPS on a bounded long request.
- Warn when the model is below the testable band.
- Store pricing/free-tier metadata where known.
- Never start a 12-task run on a model that cannot answer.

### OSS-016 — Provider/key validation UX
Status: `DONE` · merge `d524ff9` · evidence: provider 40 + post-merge provider/CLI/security/setup/async/web/API 105 passed; OpenAPI 82 paths. Test-connection endpoint, rotate/replace/delete via `secret-file://`, classified 401/403/404/timeout, no secret echo; UI + CLI controls. · Depends: OSS-001

- “Test connection” before start.
- Support pasted key, env var, and existing endpoint.
- Rotate/replace/delete a key.
- Validate provider/model/base URL combinations.
- Never render a stored key back.
- Add tests for 401/403/404/timeout.

### OSS-017 — Cost truth for free and unknown prices
Status: `DONE` · merge `f081007` · evidence: `test_benchy_cost.py` 10 passed; post-merge API/store/report/evidence/CLI/planner/contracts/web/e2e 63 passed. `benchy/costing.py`, `benchy/preflight.py`, `POST /api/v1/runs:preflight`.

- Distinguish known-free (`$0.00`) from unknown price.
- Store NIM/free-tier pricing as known-zero only when true.
- Show unknown-price calls, token usage, and budget caps.
- Add a cost preflight estimate for full vs subset.
- Test unknown price, zero price, and mixed calls.

### OSS-018 — Retention, cleanup, and disk safety
Status: `DONE` · merge `9a9078e` · evidence: retention 14 + store/CLI/evidence 20 + API/execution 8 = 49 passed post-merge; `docs/RETENTION.md`. `benchy clean` with dry-run, protected active runs/verified evidence/unknown Docker objects.

- `benchy clean` / retention policy for runs, artifacts, images, containers.
- Warn on low disk before a benchmark.
- Remove stale `benchy` containers/images safely.
- Document what is never deleted.
- Test dry-run and real cleanup.

### OSS-019 — Docs, quickstart, and launch content
Status: `DONE` · merge `9f01619` · evidence: docs contract 10 + landing/web/setup/a11y 26 passed; committed NIM canary bundle verifies offline (14 artifacts); real Chromium screenshots/GIF. `docs/QUICKSTART.md`, `LIMITATIONS.md`, `LAUNCH-POST.md`, `EXAMPLE-REPORT.md`, `DOCS-VERIFICATION.md`. No real agent PASS yet (OSS-004).

- Update docs for async setup, assistant UI, auto-concurrency, install.
- Add a real screenshot/GIF of the guided flow.
- Add known limitations and “what this is not”.
- Verify every command in the docs on a clean machine.
- Publish a launch post and a real example report.

### OSS-020 — Instance recovery and issue #24
Status: `DONE` · merge `2af91eb` · evidence: recovery 9 + worker/store/nodes/CLI 61 passed post-merge. `docs/RECOVERY.md`; durable `preempt_requests` handshake, auditable exclusions, per-attempt fences. Mid-trial resume remains explicitly unsupported (documented in `docs/LIMITS.md`).

- Fix CLI preempt checkpointing a live trial, or document it as a known
  limitation with exact behavior.
- Test worker crash/restart, lease expiry, and run recovery.
- Verify no silent exclusions after restart.
- Add a recovery runbook.

---

## 5. P1 — required for a clean launch, can follow P0

| ID | Ticket | Acceptance |
|---|---|---|
| OSS-021 | In-app notifications | Run finished/failed/cancelled; issue surfaced; no email/webhook yet |
| OSS-022 | Issue center resolution workflow | Acknowledge, assign, resolve, link run/trial/action |
| OSS-023 | Assistant trace viewer | Inspect setup/incident prompts, tool calls, budgets, redactions |
| OSS-024 | Run comparison/regression | Baseline vs candidate, paired tasks, regressions visible |
| OSS-025 | Cost/ETA estimates | Full/subset estimate, confidence, capacity and timeout warnings |
| OSS-026 | Benchmark/task selection UX | Health filters, task search, selected-count, license/provenance |
| OSS-027 | Dashboard performance | 100 runs / 1,000 trials, pagination, no UI freeze |
| OSS-028 | Accessibility audit | Keyboard-only flow, focus order, labels, contrast, reduced motion |
| OSS-029 | Browser matrix | Chrome, Firefox, Safari/WebKit, mobile viewport |
| OSS-030 | Nightly Docker job | Real daemon, derived images, health/run fixture |
| OSS-031 | Browser E2E in CI | Playwright harness for wizard, run page, issue copilot |
| OSS-032 | Upgrade/migration test | v2.0 SQLite/state → v2.1, no data loss |
| OSS-033 | macOS/WSL compatibility | Paths, Docker, permissions, installer, doctor |
| OSS-034 | Egress NAT kernel enforcement | Host iptables/NAT or explicit limitation stays |
| OSS-035 | Multi-container decision | Support or explicit unsupported error/documentation |
| OSS-036 | Harness version pinning | OpenCode/Aider/mini-swe-agent pinned and conformance-tested |
| OSS-037 | Assistant OS isolation | Run CLI assistants in a sandbox/container, not bare host |
| OSS-038 | Dependency/SBOM automation | Lockfile, audit, SBOM on release |
| OSS-039 | OTel export | Optional collector; spans/metrics; redaction tests |
| OSS-040 | Live Postgres/S3 | Requires infra; if not, keep honest seams |
| OSS-041 | Evidence signing | Ed25519/Sigstore, keyless release, unsigned disclosure |
| OSS-042 | GitHub OAuth live | Client secrets, redirect, session, project scoping tests |
| OSS-043 | Legacy site cleanup | Archive/remove evalops site; no conflicting brand |
| OSS-044 | Package naming decision | `evalops` vs `benchy`; PyPI availability/ownership |
| OSS-045 | Real case study | One real repo/harness run published with evidence |
| OSS-046 | Design-partner program | 5 partners complete demo; 3 connect repos; feedback log |
| OSS-047 | Support rota/triage | Issue SLA, labels, reproduction template, known issues |
| OSS-048 | Launch analytics (privacy) | Opt-in feedback, no tracking; activation measured manually |
| OSS-049 | License/provenance audit | Benchmarks, harnesses, fonts/assets, third-party notices |
| OSS-050 | Benchmark corpus expansion | Healthy 12–20 task subset; task load/health performance |

---

## 5b. P1b — defects and verification gaps found in real runs

These are explicit follow-ups from the first real NIM/benchmark run. They are
not feature requests; they are trust/quality work.

| ID | Ticket | Acceptance |
|---|---|---|
| OSS-066 | Full Docker integration for derived harness images | mini-swe-agent trial on a no-git image, cache hit, verified bundle |
| OSS-067 | Binary artifact/permission regression tests | bytes preserved; verifier reads 0644 artifacts; test fails on regression |
| OSS-068 | CLI `run start` 404 consistency | CLI and direct API produce the same result; regression test |
| OSS-069 | Guided default benchmark compatibility | fixture repo defaults to terminal-bench, not swe-lite |
| OSS-070 | Latency/ETA from real history | use observed per-harness/model durations; no 10s estimate for a 419s trial |
| OSS-071 | Step limit/timeout per harness benchmark | visible, configurable, task-aware, no silent hard cap |
| OSS-072 | Free-tier rate-limit handling | 429 classified, bounded retry, clear UI warning |
| OSS-073 | Task-health false-negative review | gold/verifier failures triaged; no task silently excluded for a tool bug |
| OSS-074 | T7 low-confidence action UX | show why actions are filtered; offer human review, never invent confidence |
| OSS-075 | API key storage hardening | 0600 local file, optional OS keyring, rotation/delete, no secret in logs |
| OSS-076 | Assistant prompt-injection/redaction tests | hostile repo content cannot exfiltrate secrets or mutate tasks |
| OSS-077 | Benchmark/task license and provenance audit | source, commit, license, redistribution policy for every shipped task |
| OSS-078 | Claim audit | website/docs claims match verified code; no “supported” without E2E |
| OSS-079 | Docker/WSL route flakiness | preflight, taxonomy, retry, operator message |
| OSS-080 | Crash cleanup and stale containers | no leaked benchy containers/images after crash/cancel |

---

## 6. P2 — explicitly deferred

| ID | Item | Decision |
|---|---|---|
| OSS-051 | Hosted read-only demo | After OSS launch; static seeded first |
| OSS-052 | Hosted execution SaaS | Not before auth/tenancy/billing/abuse controls |
| OSS-053 | Multi-tenancy/billing | Deferred |
| OSS-054 | Live Modal provider | Needs token/SDK; fake conformance only |
| OSS-055 | Nebius provider | Stub; not implemented |
| OSS-056 | Multi-container task support | Needs provider/network design |
| OSS-057 | Mid-trial resume | Issue #24; boundary resume may be enough |
| OSS-058 | Native Windows | WSL supported; native later |
| OSS-059 | Auto-update | Manual install first |
| OSS-060 | More harnesses (Cline, Claude Code, Codex) | Only with documented headless CLI |
| OSS-061 | More benchmark families | After Terminal-Bench/SWE path is green |
| OSS-062 | Team collaboration/sharing | Hosted concern |
| OSS-063 | Public leaderboard | Explicit non-goal |
| OSS-064 | Plugin API | After core contracts stabilize |
| OSS-065 | Localization | Not needed for launch |

---

## 7. Recommended execution order

### Sprint 1 — unattended setup
1. OSS-001 async setup start
2. OSS-002 session lifecycle
3. OSS-016 provider/key validation
4. OSS-015 model preflight
5. OSS-019 docs update for the new flow

### Sprint 2 — proof
6. OSS-005 broken task triage
7. OSS-006 real harness E2E
8. OSS-004 12-task run + first real PASS
9. OSS-017 cost truth
10. OSS-020 recovery/#24

### Sprint 3 — assistant loop + scale
11. OSS-003 incident UI/approve
12. OSS-007 live assistant setup
13. OSS-013 auto-concurrency
14. OSS-018 retention/cleanup
15. OSS-021/022 notifications/issues

### Sprint 4 — launch
16. OSS-008 install/release
17. OSS-009 public repo/site
18. OSS-010 v2.1.0
19. OSS-011 security
20. OSS-012 test gate
21. Launch content + design partners

---

## 8. Cross-cutting test matrix

Every P0 ticket must run the relevant slice:

```bash
.venv/bin/python -m pytest -q
.venv/bin/python -m pytest tests/test_docker_integration.py -q
.venv/bin/python -m benchy demo
.venv/bin/python -m benchy handoff evaluate --repo fixture://demo-harness --json
```

Plus, where applicable:

- guided setup with a real long-cloning repo
- browser E2E at 390px and 1440px
- install from wheel/sdist on a clean Python environment
- unknown price, 401, 404, timeout, Docker down
- worker restart / lease expiry
- verified bundle with `benchy verify`

---

## 9. Decisions still open

1. Public package name: `evalops` or `benchy`?
2. Public domain and hosting provider.
3. Public repository date and whether design partners get early access.
4. Whether Claude Code/Codex are launch-supported or “tested when installed”.
5. Whether multi-container tasks are explicitly unsupported at launch.
6. Whether #24 is fixed or documented as a known limitation.
7. Whether signing is required for v2.1.0 or disclosed as unsigned.
8. Whether auto-concurrency is opt-in or default for guided runs.

---

## 10. Launch-day checklist

- [ ] Public repo and history secret scan complete.
- [ ] v2.1.0 tag, wheel/sdist, release notes.
- [ ] Clean-machine install verified.
- [ ] Website deployed; all links return 200.
- [ ] GitHub CTA and install command live.
- [ ] Demo run and real PASS report published.
- [ ] Known limitations page published.
- [ ] Support rota and issue templates ready.
- [ ] Rollback plan and release owner assigned.
- [ ] Post-launch metrics/feedback collection ready.
