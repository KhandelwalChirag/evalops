# 17 — Open questions and risks

**Status:** living
**Owner:** product/engineering

These are unresolved decisions that could change the design. Each has a
recommended default and a decision point.

---

## 1. Product decisions

| # | Question | Default / recommendation | Decide by |
|---|---|---|---|
| Q1 | Is v1 local-only or local-first with a hosted option? | Local-only, but contracts cloud-ready | Phase 0 |
| Q2 | Which model provider ships first? | OpenRouter (broad catalog, BYOK) or NVIDIA NIM (already used) | Phase 0 |
| Q3 | How much manifest review is required? | Auto-approve if all gates pass and confidence high; human review otherwise | Phase 1 |
| Q4 | Is Cline in scope? | Only if a documented headless CLI/SDK exists; otherwise unsupported | Phase 1 |
| Q5 | Is OpenCode a harness only, or also an onboarding backend? | Harness first; onboarding backend optional | Phase 1 |
| Q6 | Do we support multi-container tasks in v1? | No; provider interface only | Phase 2 |
| Q7 | What is the first remote compute provider? | Modal or Nebius | Phase 2 |
| Q8 | Do we charge per seat, per run, or BYOC license? | Defer; local OSS free, cloud/team later | Phase 3 |
| Q9 | Do we publish public benchmark results? | No; private by default | Now |
| Q10 | Do we sign evidence bundles? | Later (Sigstore/cosign) | Phase 4 |

---

## 2. Technical questions

| # | Question | Default / recommendation | Decide by |
|---|---|---|---|
| T1 | SQLite vs Postgres for local? | SQLite WAL; Postgres for cloud | Phase 0 |
| T2 | Queue implementation? | DB-backed leases; no Redis/Celery | Phase 0 |
| T3 | Agent framework? | PydanticAI behind `AgentRuntime`; no LangChain | Phase 1 |
| T4 | Web stack? | React + Vite + TanStack; SSE | Phase 0 |
| T5 | How to handle verifier repeats cost? | 2 repeats scored, 3 health; configurable | Phase 0 |
| T6 | How to attribute verifier disagreement? | `VERIFIER_UNSTABLE`/`TASK_FLAKY`; exclude | Phase 0 |
| T7 | How to handle unknown price? | Explicit unknown + token caps | Phase 0 |
| T8 | How to store large transcripts? | Content-addressed artifacts; events only metadata | Phase 0 |
| T9 | How to resume mid-trial? | Boundary resume first; harness-native only if gated | Phase 2 |
| T10 | How to isolate onboarding agent? | Probe sandbox, no secrets, network allowlist | Phase 1 |
| T11 | How to test real providers in CI? | Docker nightly; provider nightly; fake for PRs | Phase 1 |
| T12 | How to handle image build time? | Single-flight cache by content key; prewarm later | Phase 1 |
| T13 | How to handle multi-model sweeps? | Run matrix; one run per arm or one run with arms | Phase 1 |
| T14 | How to store events in cloud? | Postgres + SSE; NATS later | Phase 3 |
| T15 | How to share evidence? | Bundle export + signed links later | Phase 4 |

---

## 3. Spikes

| Spike | Question | Time-box |
|---|---|---|
| S1 | Aider headless on Terminal-Bench images | 2 days |
| S2 | OpenCode headless exit/artifacts/config | 2–3 days |
| S3 | Cline headless CLI/SDK existence | 1 day |
| S4 | Terminal-Bench artifact copy + verifier repeats cost | 2 days |
| S5 | Onboarding agent success on 5 OSS repos | 5 days |
| S6 | SQLite queue concurrency and lease behavior | 2 days |
| S7 | Docker security profile vs harness install needs | 3 days |
| S8 | Aider/OpenCode model-id mapping through gateway | 2 days |

---

## 4. Risks

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Onboarding agent unreliable | High | High | Deterministic scanner, gates, human review, adapter escape hatch |
| Cline has no headless mode | Medium | Medium | Mark unsupported; do not automate GUI |
| OpenCode headless changes | Medium | Medium | Pinned version + conformance tests |
| Benchmark licensing | Medium | High | Private default; legal review before public hosting |
| Verifier flakiness | High | High | Repeats, `VERIFIER_UNSTABLE`, exclusion, evidence |
| Sandbox escape | Low/Medium | Critical | Provider hardening, no host mounts, egress, conformance |
| Cost overruns | Medium | High | Token caps, budget kill, price truth |
| Docker image build time | High | Medium | Cache, prewarm, small images |
| SQLite concurrency | Medium | Medium | Single writer, WAL, Postgres for scale |
| Agent cost | Medium | Medium | Per-episode budgets, cheaper fallback |
| Scope creep | High | High | Phase gates, non-goals |
| Multi-tenant security | Medium | Critical | Defer to Phase 4, design isolation now |
| Provider API drift | High | Medium | Conformance + nightly tests |
| Legal/ToS of harnesses | Medium | Medium | Check licenses; no redistribution without permission |

---

## 5. Explicit assumptions

- The user has Docker locally for v1.
- The user can provide an OpenAI-compatible endpoint or OpenRouter/NIM key.
- Aider/OpenCode/mini-swe-agent can run headless; otherwise they are unsupported.
- Terminal-Bench tasks with separate verifiers are available.
- Benchmark content can be used privately; public hosting needs review.
- One experienced engineer can build the MVP with agentic assistance.

If any assumption fails, the roadmap changes, not the trust principles.
