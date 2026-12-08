# Benchy — product and engineering documentation

**Status:** design baseline for v1 implementation
**Product:** Benchy
**Measurement kernel:** evalops
**Last updated:** 2026-10-27

Benchy is the hands-off benchmarking and evaluation platform for coding agents.
A user connects a GitHub repository, selects benchmarks and models, and Benchy
handles harness discovery, environment construction, execution, recovery,
verification, and reporting.

This directory is the source of truth for **what we are building**, **why**, and
**the contracts core development must implement**. It is intentionally more
specific than a pitch deck and less specific than code.

---

## Reading order

| # | Document | Answers |
|---|---|---|
| 00 | [Product brief](00-product-brief.md) | What is Benchy, who is it for, why does it exist? |
| 01 | [PRD](01-prd.md) | What must v1 do, and what is explicitly out of scope? |
| 02 | [Architecture](02-architecture.md) | How is the system shaped, and where are the boundaries? |
| 03 | [Domain model](03-domain-model.md) | What are the entities, states, events, and invariants? |
| 04 | [Agent runtime](04-agent-runtime.md) | How do we safely trust coding agents and frontier models? |
| 05 | [Harness onboarding](05-harness-onboarding.md) | How does an arbitrary repo become a runnable harness? |
| 06 | [Benchmarks and models](06-benchmarks-and-models.md) | How are benchmarks, models, and cost represented? |
| 07 | [Execution and scheduling](07-execution-and-scheduling.md) | How does work get placed, isolated, scaled, and cleaned up? |
| 08 | [Reliability and recovery](08-reliability-and-recovery.md) | What happens when things fail mid-run? |
| 09 | [Security and isolation](09-security-and-isolation.md) | What is the threat model and the sandbox boundary? |
| 10 | [Observability and evidence](10-observability-and-evidence.md) | How is the run traced, observed, and proven? |
| 11 | [API spec](11-api-spec.md) | What is the control-plane API and event stream? |
| 12 | [Web UX](12-web-ux.md) | What does the live product look like? |
| 13 | [Testing and quality](13-testing-and-quality.md) | How do we know it works? |
| 14 | [Roadmap and milestones](14-roadmap-and-milestones.md) | In what order do we build it? |
| 15 | [Decisions](15-decisions.md) | What is decided, and why? |
| 16 | [MVP acceptance](16-mvp-acceptance.md) | What exactly is the first demo? |
| 17 | [Open questions](17-open-questions.md) | What is still unresolved? |
| 18 | [Glossary](18-glossary.md) | What do the terms mean? |
| 19 | [Core development plan](19-core-development-plan.md) | What do we build first, in what order? |
| 20 | [Implementation map](20-implementation.md) | What was delivered, how is each acceptance criterion proven, and what is honestly deferred? |

The release gate — browser E2E, Docker integration, install matrix,
upgrade/migration, performance, and accessibility smoke — is documented in
[`docs/LAUNCH-TEST-GATE.md`](../LAUNCH-TEST-GATE.md).

Operator and launch docs live alongside this corpus:

| Document | Answers |
|---|---|
| [`QUICKSTART.md`](../QUICKSTART.md) | How does a newcomer go from install to a verified bundle? |
| [`CLI.md`](../CLI.md) | What does every command and flag do? |
| [`RUNTIME.md`](../RUNTIME.md) | How does it run, isolate, store, and sign? |
| [`CONSOLE.md`](../CONSOLE.md) | What does the web console look like, screen by screen? |
| [`TRUST.md`](../TRUST.md) | What is guaranteed, and which test enforces it? |
| [`LIMITATIONS.md`](../LIMITATIONS.md) | What is this not, and which live gaps remain? |
| [`EXAMPLE-REPORT.md`](../EXAMPLE-REPORT.md) | What does a real report look like, and how is it verified? |
| [`DOCS-VERIFICATION.md`](../DOCS-VERIFICATION.md) | Which documented commands were actually run, with what result? |
| [`LAUNCH-POST.md`](../LAUNCH-POST.md) | What can be claimed publicly, with evidence? |
| [`benchy/setup-api.md`](setup-api.md) | What is the guided setup/async job contract? |
| [`benchy/assistant-incidents.md`](assistant-incidents.md) | How does proposal-only diagnosis and human approval work? |
| [`RETENTION.md`](../RETENTION.md) | What does cleanup never delete? |
| [`RECOVERY.md`](../RECOVERY.md) | What happens after a crash, lease expiry, or preemption? |

---

## The ten decisions that shape the build

1. **Benchy is the product; evalops is the measurement kernel.** We wrap and
   promote evalops; we do not rewrite it.
2. **Local-first, provider-ready.** SQLite + filesystem + Docker first;
   Postgres + S3 + remote node agents later behind the same contracts.
3. **Python modular monolith.** FastAPI + Pydantic + SQLAlchemy for the control
   plane and engine; React + Vite for the web app.
4. **Agents propose; deterministic gates dispose.** Agents never mutate tasks,
   tests, verifiers, gold data, or scores.
5. **Every side effect is an event or a typed action.** The event log is the
   truth; reports and UI are projections.
6. **One trial gets one fresh sandbox group.** The verifier always runs in a
   separate fresh sandbox.
7. **Checkpoints are keyed to environment and manifest hashes.** Corrupt or
   incompatible checkpoints fail closed and are disclosed.
8. **A failure is only a model failure when it is reproducible.** Verifier
   instability is detected and excluded, never counted as a loss.
9. **Cost and tokens are first-class measurements.** Unknown price is explicit;
   token caps enforce budget even when price is unknown.
10. **No public leaderboard.** Benchy is private regression and evaluation
    infrastructure. Public benchmark hosting is a separate, licensed product.

---

## How to use these docs

- **Engineers:** implement against the contracts and acceptance criteria in
  each document. If a document is ambiguous, add a decision to
  [15-decisions.md](15-decisions.md) before coding.
- **Coding agents:** treat each document as a specification. Do not invent
  entities, states, or endpoints that are not described here without updating
  the docs first.
- **Reviewers:** check that code matches the invariants and that tests map to
  the acceptance criteria.
- **Product:** changes to scope go through the PRD; changes to architecture go
  through the decisions log.

---

## Change control

- **PRD changes** require an explicit scope decision.
- **Domain/contract changes** require an update to
  [03-domain-model.md](03-domain-model.md) and the relevant contract tests.
- **Architecture changes** require a new entry in
  [15-decisions.md](15-decisions.md).
- **Agent behavior changes** require an update to
  [04-agent-runtime.md](04-agent-runtime.md) and the planted-failure suite.
- **Security changes** require an update to
  [09-security-and-isolation.md](09-security-and-isolation.md).

The docs are part of the product. A behavior that is not documented is not
finished.
