# 19 — Core development plan

**Status:** execution plan for Phase 0–1
**Owner:** engineering
**Depends on:** [14-roadmap-and-milestones.md](14-roadmap-and-milestones.md)

This is the bridge from documents to code: workstreams, epics, tickets, and the
order to build them.

---

## 1. Workstreams

| ID | Workstream | Outcome |
|---|---|---|
| W1 | Contracts and schema | Frozen domain model, migrations, generated client |
| W2 | Durable state | Event store, projections, queue, leases, resume |
| W3 | Engine integration | evalops trial/verifier/gateway/evidence behind the control plane |
| W4 | API and CLI | End-to-end control surface |
| W5 | Onboarding | Scanner + agent + gates + manifest freeze |
| W6 | Execution | Docker provider, sandbox lifecycle, GC, security profile |
| W7 | Guardian | Deterministic monitor, recovery actions, checkpoints |
| W8 | Web | Connect → plan → run console → evidence |
| W9 | Quality | Contract, provider, harness, agent, security, e2e tests |

---

## 2. Epics and tickets

### W1 — Contracts and schema

**Epic W1.1 — Domain contracts**

- Adopt/split `evalops/contracts` into `benchy/contracts`.
- Add `RunSpec`, `RunPlan`, `Run`, `Trial`, `Attempt`, `AgentRun`, `Proposal`.
- Add `schema_version` and `to_dict`/`from_dict`.
- Add canonical hashing.
- Delete or archive unused contract code.

**Epic W1.2 — Persistence**

- SQLAlchemy models for all entities.
- Alembic initial migration.
- SQLite and Postgres compatibility tests.
- Repository layer; no SQL in routes.

**Epic W1.3 — Generated client**

- FastAPI OpenAPI export.
- `openapi-typescript` generation.
- CI check that the client is current.

**Exit:** round-trip tests pass; migrations run on empty and existing DBs.

---

### W2 — Durable state

**Epic W2.1 — Event store**

- Append-only events with per-run seq.
- Fsync and idempotent insert.
- JSONL export.
- Projection rebuild tool.

**Epic W2.2 — Queue and leases**

- Trial queue projection.
- Claim with lease + fence.
- Heartbeat, expiry, requeue.
- Stale-writer rejection test.

**Epic W2.3 — Resume**

- Run config identity check.
- Mark interrupted trials.
- Skip terminal trials.
- Restore spend/quarantine.
- Recovery block in report.

**Exit:** kill/restart test passes with zero duplicate terminal trials.

---

### W3 — Engine integration

**Epic W3.1 — Trial executor adapter**

- Wrap evalops `TrialRunner` behind a control-plane service.
- Pass run/trial labels to providers.
- Persist results/checkpoints.

**Epic W3.2 — Verifier repeatability**

- Add `verification.repeats`.
- Run verifier N times on same artifacts.
- Compare verdicts/CTRF.
- Classify `VERIFIER_UNSTABLE`.
- Store all repeats in evidence.

**Epic W3.3 — Cost truth**

- `CostAccountant` returns `(usd, known, tokens)`.
- Report/JSON/HTML show unknown explicitly.
- Token caps enforced.
- Internal vs evaluated agent spend separated.

**Exit:** flaky verifier and unknown-price tests pass.

---

### W4 — API and CLI

**Epic W4.1 — API**

- Projects, sources, harnesses, benchmarks, endpoints, runs, actions.
- SSE stream.
- Problem+json errors.
- Idempotency on mutations.

**Epic W4.2 — CLI**

- `benchy up`, `run`, `watch`, `report`, `verify`, `harness scan`, `models`.
- `--json`.
- Stable exit codes.
- `benchy ci` stub.

**Exit:** MVP scenario can be driven entirely from CLI.

---

### W5 — Onboarding

**Epic W5.1 — Deterministic scanner**

- Repo inventory.
- Ecosystem/entrypoint detection.
- Fallback manifest.

**Epic W5.2 — Agent runtime**

- `AgentSpec` loader.
- Typed tools (fs/shell/git/http/propose).
- Budgets, loop detection, schema validation.
- Trace artifacts.

**Epic W5.3 — Gate runner**

- Nine required gates.
- Probe sandbox.
- Evidence per gate.
- Retry loop.

**Epic W5.4 — Harness manifests**

- Aider.
- mini-swe-agent.
- OpenCode.
- Cline conditional.

**Exit:** Aider onboards; mini-swe-agent remains green; unsupported is honest.

---

### W6 — Execution

**Epic W6.1 — Docker provider**

- Labels, stats, logs, timeout kill.
- Single-flight image build.
- Orphan reconciliation.
- Security profile.

**Epic W6.2 — Local scheduler**

- Capacity-aware admission.
- Queue → lease → group.
- Cleanup on every path.

**Epic W6.3 — Provider conformance**

- 10-point suite.
- CI job.

**Exit:** no orphans; no oversubscription; conformance passes.

---

### W7 — Guardian

**Epic W7.1 — Deterministic monitor**

- OOM, exit, timeout, 429/5xx, disk, digest drift, missing transcript.
- Event emission.

**Epic W7.2 — Recovery executor**

- Typed actions, idempotency, audit.
- Retry/requeue/rebuild/quarantine.

**Epic W7.3 — Checkpoints**

- Trial-boundary write/restore.
- Compatibility check.
- Fail-closed rejection.

**Epic W7.4 — LLM diagnosis**

- Digest + proposal-only.
- Budget + fallback.
- Planted-failure evaluation.

**Exit:** injected OOM recovers; corrupt checkpoint discloses; no duplicate work.

---

### W8 — Web

**Epic W8.1 — Shell**

- Layout, navigation, auth placeholder.
- API client, SSE hook.

**Epic W8.2 — Onboarding**

- Connect repo.
- Manifest review.
- Gate progress.
- Freeze.

**Epic W8.3 — Run**

- Plan.
- KPI strip, trial grid, timeline.
- Trial detail: terminal, transcript, verifier, files, recovery.

**Epic W8.4 — Evidence/report**

- Artifact viewer.
- Report.
- Verify command.
- Compare.

**Exit:** MVP scenario is doable without CLI.

---

### W9 — Quality

- Contract tests.
- Provider conformance.
- Harness conformance.
- Agent planted-failure suite.
- Security tests.
- E2E Playwright.
- Nightly Docker/Postgres/agent jobs.

**Exit:** CI gates enforce the trust claims.

---

## 3. Build order

```
W1 contracts ─┬─► W2 state ─┬─► W3 engine ─┬─► W4 API/CLI ─┬─► W8 web
              │             │              │               │
              └─► W6 docker ┘              ├─► W5 onboarding
                                           └─► W7 guardian
W9 quality runs alongside every workstream.
```

### First 10 working days

1. Freeze domain v1 + migrate contracts.
2. SQLite event store + events API.
3. Queue + lease + resume skeleton.
4. Docker provider labels + GC.
5. FastAPI health + runs + SSE.
6. CLI `up`, `run`, `watch`.
7. Fix cost truth.
8. Add verifier repeats.
9. Aider scanner/manifest (no agent yet).
10. E2E fixture: fake harness + fake model + one task.

The goal of the first 10 days is a **thin vertical slice**, not a polished
product.

---

## 4. Definition of ready

A ticket is ready when:

- the contract/entity is defined;
- the state transition is defined;
- the error behavior is defined;
- the acceptance test is written;
- the security impact is considered;
- the UI/API shape is known (if applicable).

---

## 5. Definition of done

- Code + tests.
- Contract/schema updated.
- Docs updated.
- Event/audit emitted.
- Error paths covered.
- No secret/log leak.
- CI green.
- Demo scenario still passes.

---

## 6. First sprint backlog (suggested)

| # | Ticket | Workstream |
|---|---|---|
| 1 | Freeze domain v1 and directory layout | W1 |
| 2 | Adopt/split contracts; delete dead code | W1 |
| 3 | SQLAlchemy models + initial migration | W1 |
| 4 | Event store + JSONL export + projection rebuild | W2 |
| 5 | Queue + lease + fence tables and tests | W2 |
| 6 | Resume service + config identity check | W2 |
| 7 | Docker labels/stats/timeout kill/GC | W6 |
| 8 | FastAPI skeleton + health + OpenAPI | W4 |
| 9 | Runs/trials/events endpoints + SSE | W4 |
| 10 | CLI `up`, `run`, `watch` | W4 |
| 11 | CostAccountant + report visibility | W3 |
| 12 | Verifier repeats + `VERIFIER_UNSTABLE` | W3 |
| 13 | Deterministic scanner + Aider manifest draft | W5 |
| 14 | Probe sandbox + gate runner (install/headless) | W5 |
| 15 | E2E fake-provider fixture | W9 |

---

## 7. Parallelization

A team of 3 can split:

- **A:** W1 + W2 + W4 (contracts, state, API/CLI)
- **B:** W3 + W6 + W7 (engine, Docker, guardian)
- **C:** W5 + W8 + W9 (onboarding, web, tests)

Solo: follow the vertical slice order; do not build the web before the API/SSE.

---

## 8. What not to do in Phase 0–1

- Do not build a plugin marketplace.
- Do not add multi-tenancy.
- Do not add a second remote provider.
- Do not build a custom sandbox.
- Do not build a public leaderboard.
- Do not let the onboarding agent mutate measurement material.
- Do not ship unknown cost as zero.
- Do not ship a verifier repeat feature without evidence.

---

## 9. Engineering conventions

- Python: `ruff`, `mypy`/`pyright`, `pytest`, `uv`.
- Web: `eslint`, `prettier`, `tsc`, `vitest`/Playwright, `pnpm`.
- One module per boundary; no circular imports.
- No SQL in route handlers.
- No raw `print`; use structured logging.
- Every persisted object has a schema version.
- Every external call has a timeout.
- Every retry is bounded.
- Every secret is a reference.
- Every long operation is cancellable.

---

## 10. Core development exit criteria

Phase 0–1 is complete when:

- [MVP acceptance](16-mvp-acceptance.md) passes.
- Contract and provider tests pass.
- Cost truth and verifier repeats are enforced.
- Aider onboards and runs headless.
- The live UI shows the run.
- Evidence verifies independently.
- A crash resumes without duplicate work.
- No P0/P1 security issue.
