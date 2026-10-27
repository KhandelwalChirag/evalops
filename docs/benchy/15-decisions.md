# 15 — Decisions

**Status:** living log
**Owner:** engineering

Each entry is an architecture decision record (ADR) in lightweight form. A
decision is not final unless it has a status and consequences.

---

## D1 — Python modular monolith

**Status:** accepted

**Context:** We need to ship quickly, reuse evalops, integrate with agent/LLM
tooling, and keep the system easy to reason about.

**Decision:** Use Python 3.12+ for the control plane, engine, scheduler, agents,
and providers. Use FastAPI + Pydantic v2. Keep a modular monolith with strict
import boundaries. Do not split into microservices in v1.

**Consequences:**

- Reuse evalops and the Python agent ecosystem.
- I/O-bound workload means Python runtime is not the bottleneck.
- One language for backend; TypeScript only for the web.
- Boundaries must be enforced by tests/import rules.
- A future Go/Rust worker is possible behind a provider/worker interface.

---

## D2 — SQLite now, Postgres later

**Status:** accepted

**Context:** Local-first is a core product property. Cloud/team deployment
needs concurrency and durability beyond SQLite.

**Decision:** Use SQLAlchemy 2 + Alembic. SQLite (WAL) is the default local
store. Postgres is the cloud store. The same repositories and migrations support
both. Use JSON columns carefully; do not rely on SQLite-specific SQL in domain
code.

**Consequences:**

- One-command local install.
- Cloud migration is an adapter change, not a rewrite.
- Queue semantics differ: SQLite uses a single writer; Postgres uses
  `FOR UPDATE SKIP LOCKED`.
- Test both backends in CI (Postgres in nightly).

---

## D3 — DB-backed queue and leases

**Status:** accepted

**Context:** Long runs need durable work distribution and crash recovery. Redis,
Celery, and Temporal add operational complexity.

**Decision:** Use a database-backed queue with leases and fencing tokens. A
worker claims a trial, heartbeats, and writes with a fence. Expired leases
requeue the trial. Add NATS/Redis only when multi-node event fanout or throughput
requires it.

**Consequences:**

- No extra service in local mode.
- Leases and idempotency are explicit.
- Scheduler tests can run against SQLite and Postgres.
- Very high throughput may require a dedicated queue later.

---

## D4 — Agents propose; deterministic gates dispose

**Status:** accepted

**Context:** Frontier coding agents are good at repo exploration and diagnosis,
but unsafe as direct mutators of the measurement path.

**Decision:** Every agent runs under an `AgentSpec` with typed tools, budgets,
sandbox, and output schema. It emits a `Proposal`. Deterministic gates and typed
executors apply it. Agents have no verbs for editing tasks, tests, verifiers,
gold, or scores.

**Consequences:**

- Blast radius is bounded.
- Prompt injection cannot grant a missing tool.
- Every proposal is auditable.
- Some repairs require human approval by design.
- Agent reliability can be measured with a planted-failure suite.

---

## D5 — React + Vite SPA, SSE for live updates

**Status:** accepted

**Context:** The web app is a live control surface. We want fast iteration and
simple deployment.

**Decision:** Use React 19 + TypeScript + Vite + TanStack Router/Query +
Tailwind/shadcn. Serve the static build from FastAPI in local mode. Use SSE for
run event streams; WebSocket only for interactive terminal attach. Generate the
TypeScript client from OpenAPI.

**Consequences:**

- No Next.js server complexity in v1.
- One-way event stream is simpler and reconnects cleanly.
- Terminal attach needs a WebSocket path later.
- A separate marketing site can use static generation.

---

## D6 — Content-addressed evidence

**Status:** accepted

**Context:** Results must be verifiable without trusting the service.

**Decision:** Store artifacts by SHA-256. Hash-chain the run manifest. Export a
portable bundle. `benchy verify` recomputes everything and fails loudly. Signed
attestations are a later addition.

**Consequences:**

- Deduplication and tamper evidence.
- Bundle verification is independent.
- Large artifacts need streaming.
- Signing/SBOM are Phase 4+.

---

## D7 — Harness manifests, not custom adapters by default

**Status:** accepted

**Context:** Every harness integration should not require Python code.

**Decision:** A `HarnessManifest` describes install, entrypoint, env, headless
flags, artifacts, and resources. Built-in adapters (mini-swe-agent) remain as an
escape hatch. Onboarding produces manifests. Gates prove them.

**Consequences:**

- Onboarding scales across harnesses.
- Custom logic is an exception, reviewed and frozen.
- The manifest schema becomes a product contract.
- Some harnesses may need a plugin adapter.

---

## D8 — Separate compute providers from model providers

**Status:** accepted

**Context:** Nebius/AWS/GCP/Modal run containers; OpenRouter/NIM/OpenAI serve
inference. Conflating them creates a brittle abstraction.

**Decision:** `ExecutionProvider`/`NodeManager` handles compute.
`ModelProvider`/gateway handles inference. A vendor may implement both, but the
interfaces are distinct.

**Consequences:**

- Clear contracts and conformance suites.
- Model routing is independent of sandbox placement.
- A provider can be swapped without changing the engine.

---

## D9 — No public leaderboard

**Status:** accepted

**Context:** Public benchmarks are expensive, legally sensitive, and crowded by
Harbor/Artificial Analysis. The product's value is private regression and
evidence.

**Decision:** Benchy is private-by-default. Public benchmark hosting is a
separate, licensed product, not v1.

**Consequences:**

- Focus on private suites and CI.
- Avoid benchmark licensing exposure in v1.
- Community leaderboards are out of scope.

---

## D10 — Verifier repeatability is a first-class feature

**Status:** accepted

**Context:** A real run in the current repo showed a known verifier flake
classified as a model failure. That violates the product's core trust claim.

**Decision:** Re-run the verifier on the same artifacts. If verdicts disagree,
classify `VERIFIER_UNSTABLE`/`TASK_FLAKY` and exclude with evidence. Never count
as `MODEL_FAIL`. Record `verdict_confidence` and all repeats.

**Consequences:**

- More verifier compute per trial.
- Higher trust in every score.
- Task health must sample more than once.
- The report must show repeats and disagreement.
- This is a release gate, not an optimization.

---

## D11 — No Temporal/Celery/Kafka in v1

**Status:** accepted

**Context:** Durable workflows are attractive, but operational overhead slows a
local-first product.

**Decision:** Implement the state machine, queue, leases, and recovery in the
control plane. Keep the interfaces narrow so a workflow engine can replace the
scheduler later.

**Consequences:**

- More code to own (queue/leases/recovery).
- No extra services locally.
- Easier debugging and portability.
- Revisit at Phase 3 if remote scheduling becomes complex.

---

## D12 — Store raw prompts/responses as artifacts, not events

**Status:** accepted

**Context:** Events must stay small and secret-free. Transcripts are large and
may contain sensitive code.

**Decision:** Events carry metadata and hashes. Transcripts and tool outputs are
content-addressed artifacts with access control and retention.

**Consequences:**

- Efficient event replay.
- Access control and redaction apply to artifacts.
- Evidence bundle includes transcripts by reference.
- Retention policy must cover artifacts.

---

## D13 — GitHub OAuth/App over a third-party identity vendor

**Status:** accepted (deferred implementation)

**Context:** Users already connect GitHub repos. We need repo access and user
identity.

**Decision:** Use GitHub OAuth for user sessions and a GitHub App for repo
access in Phase 4. Avoid a separate identity vendor in v1.

**Consequences:**

- Fewer vendors.
- GitHub-specific; acceptable for the target audience.
- SSO/SAML is an enterprise later add-on.

---

## D14 — No custom sandbox runtime

**Status:** accepted

**Context:** Sandboxing is hard and commoditized.

**Decision:** Use Docker locally and provider APIs remotely. Invest in
isolation policy, verification, and benchmark semantics, not a new runtime.

**Consequences:**

- Faster delivery.
- Dependence on provider security.
- Provider conformance/security tests are mandatory.
- Multi-container support follows provider capabilities.

---

## Decision template

When adding a decision:

```markdown
## Dn — Title

**Status:** proposed | accepted | superseded

**Context:** Why this decision is needed.

**Decision:** What we will do.

**Consequences:** Trade-offs, follow-ups, and what becomes harder.
```
