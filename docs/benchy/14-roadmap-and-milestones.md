# 14 — Roadmap and milestones

**Status:** baseline
**Owner:** product/engineering
**Depends on:** [01-prd.md](01-prd.md), [16-mvp-acceptance.md](16-mvp-acceptance.md)

This roadmap is deliberately local-first. The product must be excellent on one
machine before it is distributed.

---

## 1. Phase summary

| Phase | Outcome | Duration (solo) | Exit |
|---|---|---|---|
| **0 — Foundations** | Trust kernel is durable and honest | 2–4 weeks | Resume, cost truth, verifier repeats, DB state |
| **1 — Walking skeleton** | One hands-off run, local | 4–6 weeks | Repo → Aider → 2 tasks → live UI → verified bundle |
| **2 — Reliability** | Overnight runs don't lose work | 6–8 weeks | Guardian, checkpoints, OpenCode, local autoscaling |
| **3 — Providers** | Run beyond one laptop | 6–8 weeks | Remote node + Modal/Nebius + autoscaling |
| **4 — Productization** | A team can use it | 8–12 weeks | Auth, Postgres/S3, CI, sharing |
| **5 — Ecosystem** | Catalog, marketplace, attestations | ongoing | Public/private catalog |

Estimates assume one experienced full-stack engineer with agentic coding
assistance. A team of 2–3 compresses phases 1–3 but adds coordination cost.

---

## 2. Phase 0 — Foundations (2–4 weeks)

### Goals

Make the existing trust kernel true to its claims.

### Deliverables

- Adopt `evalops/contracts` as the real control-plane contracts.
- SQLite event store + projections.
- DB-backed queue + leases + fencing.
- Trial-boundary resume + run lock.
- Cost truth:
  - unknown price explicit;
  - token caps;
  - budget enforcement independent of price.
- Verifier repeats + `VERIFIER_UNSTABLE`.
- Docker labels, orphan GC, timeout kill.
- Fix known UX bugs (suite init, init fallback, multi-model run-id, timeout).
- FastAPI skeleton + OpenAPI + generated TS client.

### Exit criteria

- Kill the controller mid-run; resume skips completed trials.
- A 60-call unknown-price run cannot show `$0.00` as known.
- A verifier that alternates PASS/FAIL is excluded, not scored as a model loss.
- No orphan containers after restart.
- Contract tests pass.

### Risks

- Scope creep into UI.
- Contract migration churn.
- Hidden assumptions in existing evalops tests.

---

## 3. Phase 1 — Walking skeleton (4–6 weeks)

### Goals

One complete hands-off run, locally, with Aider.

### Deliverables

- GitHub repo input (public; private via token).
- Deterministic scanner + Onboarding Agent.
- Harness gate runner.
- Aider manifest + mini-swe-agent manifest.
- Terminal-Bench subset (artifact mode) + one patch-mode suite.
- One model provider (OpenRouter or NIM).
- Local Docker execution.
- Run planner + queue + worker.
- Live web console (SSE), trial grid, terminal, transcript, evidence.
- Report + bundle verify.
- One injected OOM recovered.

### Exit criteria

The [MVP acceptance](16-mvp-acceptance.md) passes end to end.

### Risks

- Aider model-id/API compatibility.
- Terminal-Bench image build time.
- Onboarding agent reliability.
- UI scope.

---

## 4. Phase 2 — Reliability (6–8 weeks)

### Goals

Overnight runs survive failures without repeating work.

### Deliverables

- Run Guardian:
  - deterministic monitor;
  - heuristics;
  - proposal-only diagnosis;
  - recovery executor.
- Checkpoint store + fail-closed resume.
- Heartbeats + lease expiry + requeue.
- Local autoscaling (capacity-aware concurrency).
- OpenCode manifest + gates.
- Security hardening:
  - network policy;
  - capabilities;
  - non-root;
  - secret proxy;
  - metadata block.
- Planted-failure suite for agents.
- Cost dashboard.

### Exit criteria

- Kill worker, API, or node: no completed trial repeats.
- OOM, 429, timeout, disk full are recovered or disclosed.
- OpenCode passes or reports a precise unsupported reason.
- No secret in any sandbox/bundle.
- Guarded run continues under deterministic policy when the LLM is down.

### Risks

- Cline/OpenCode headless instability.
- Checkpoint semantics for harnesses without native resume.
- Docker resource enforcement differences across platforms.

---

## 5. Phase 3 — Providers and scale (6–8 weeks)

### Goals

Run beyond one laptop, with dynamic resources.

### Deliverables

- Remote node agent (heartbeat, create/destroy/exec).
- One cloud provider: Modal or Nebius.
- Provider conformance + security profile.
- Dynamic autoscaling: queue depth, cost ceiling, drain/preempt.
- Multi-model sweeps.
- GitHub Action / CI mode.
- Per-run cost ceilings and alerts.

### Exit criteria

- A 20-task suite runs across local + one cloud provider.
- Scale up/down with recorded reasons.
- Preemption checkpoints and resumes.
- Provider conformance passes.
- Cost stays under the ceiling.

### Risks

- Provider API drift.
- Network/egress differences.
- Image pull/build latency.
- Cost overruns.

---

## 6. Phase 4 — Productization (8–12 weeks)

### Goals

A team can use Benchy without hand-holding.

### Deliverables

- GitHub OAuth/App, projects, roles.
- Postgres + S3.
- Shareable evidence links.
- GitHub App / PR comments.
- Retention, audit logs.
- Billing/credits or BYOC licensing.
- Benchmark provenance/licensing workflow.
- SSO later.

### Exit criteria

- External team onboards.
- Multi-user project isolation.
- Evidence sharing works without local DB.
- Run history is durable and searchable.

### Risks

- Multi-tenant security.
- Billing complexity.
- Benchmark licensing.
- Support load.

---

## 7. Phase 5 — Ecosystem

- Public/private benchmark catalog.
- Harness marketplace.
- Provider marketplace.
- Signed evidence attestations.
- Published automation reliability metrics.
- Community adapters.

This phase is demand-driven. Do not build it early.

---

## 8. Dependencies

| Dependency | Needed by | Notes |
|---|---|---|
| Docker | Phase 0 | Local execution |
| Aider | Phase 1 | First new harness |
| Terminal-Bench subset | Phase 1 | Artifact mode |
| One model provider | Phase 1 | OpenRouter or NIM |
| OpenCode | Phase 2 | Harness + possible onboarding backend |
| Modal/Nebius | Phase 3 | Remote compute |
| GitHub OAuth/App | Phase 4 | Private repos and CI |
| Postgres/S3 | Phase 4 | Team deployment |
| Legal review | Phase 4/5 | Benchmark licensing |

---

## 9. Milestones

| Milestone | Definition | Gate |
|---|---|---|
| **M0** Foundations | Trust kernel durable | Phase 0 exit |
| **M1** Demo | One hands-off Aider run | MVP acceptance |
| **M2** Reliable | Crash/OOM/restart safe | Phase 2 exit |
| **M3** Scaled | Local + cloud workers | Phase 3 exit |
| **M4** Product | Team onboarding | Phase 4 exit |
| **M5** Ecosystem | Catalog/marketplace | demand-driven |

---

## 10. What to defer

- Public leaderboard.
- Multi-cloud.
- Kubernetes.
- Multi-tenancy.
- Billing.
- Agent-authored verifiers.
- Cline if no headless mode.
- Custom sandbox runtime.
- General observability features.

---

## 11. Success metrics by phase

| Phase | Metric |
|---|---|
| 0 | Resume success >95%; zero silent cost |
| 1 | Time-to-first-trial <15 min; Aider green |
| 2 | Auto-recovery >90%; no duplicate trials |
| 3 | 20-task run across 2 providers; budget respected |
| 4 | 5 design partners; weekly active runs |
| 5 | External adapters/benchmarks contributed |
