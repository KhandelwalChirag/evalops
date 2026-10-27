# 00 — Product brief

**Status:** baseline
**Owner:** product
**Depends on:** none

---

## 1. One-liner

**Benchy is the hands-off benchmarking and evaluation platform for coding
agents.** Connect a repo, pick benchmarks and models, and get a trustworthy,
reproducible evaluation — locally or on your own cloud — without writing
adapter or orchestration code.

---

## 2. The problem

Agent and harness teams change prompts, models, tools, and scaffolding every
week. They need to know:

- Did this change make the agent better or worse on the tasks we care about?
- Did the environment or verifier change the result?
- Was that failure real, or infrastructure, or a flaky verifier?
- Can we prove the number to someone who does not trust us?

Today they either:

- run ad-hoc scripts and lose state when the laptop sleeps,
- hand-build environment and retry logic,
- use public leaderboards that do not measure their private tasks,
- use trace/eval platforms that do not run sandboxed repo-level sweeps,
- or spend weeks writing adapters for each harness.

The pain is not “run one benchmark.” The pain is **running the whole thing
reliably, repeatedly, and defensibly**.

---

## 3. Who it is for

### Primary: agent / harness teams

Open-source and internal teams shipping a coding agent. They have a repo, a
private task set, and a model endpoint. They need regression testing before a
release.

### Secondary: platform / developer-productivity teams

Enterprises building internal coding agents with private repositories and strict
data-egress rules. They need a local or self-hosted evaluation control plane.

### Tertiary: benchmark maintainers and auditors

Teams that need verification audits, reproducibility checks, and evidence
bundles for benchmark results.

### Not the initial customer

- Public leaderboard operators
- General LLM observability buyers
- Model training teams
- Teams that only want a one-off benchmark score

---

## 4. The promise

The user supplies three things:

1. a **GitHub repository** (harness/agent),
2. the **benchmarks** they want to run,
3. the **models** for each benchmark.

Benchy handles:

- repo exploration and headless-mode discovery,
- environment construction and dependency installation,
- benchmark task selection and health checks,
- sandbox provisioning and isolation,
- model routing, transcripts, cost, and budget,
- scheduling and dynamic concurrency,
- watchdog monitoring, repair, retry, and resume,
- verification and evidence,
- live observability and a final report.

**Hands-off does not mean opaque.** The user can inspect the proposed harness
manifest, the plan, every action, every transcript, and every artifact.

---

## 5. Why now

- Coding agents are evaluated weekly, but private regression testing is still
  hand-built.
- Verification quality is the weakest link: false positives, false negatives,
  and verifier flakiness are widely acknowledged but rarely handled.
- Sandbox providers (Modal, E2B, Daytona, Nebius, cloud sandboxes) have made
  compute a commodity; the missing layer is benchmark-level semantics.
- Open harnesses (Aider, OpenCode, Cline, mini-swe-agent) create a real,
  reachable first cohort.
- Frontier models are now good enough to inspect unfamiliar repos and propose
  harness manifests — with deterministic guardrails.

---

## 6. Differentiation

| Player | What they do | Why Benchy is different |
|---|---|---|
| Harbor / Terminal-Bench | Sandboxed benchmark execution framework | Benchy adds hands-off onboarding, private suites, recovery, evidence, live control plane, and multi-provider operation |
| SWE-bench harnesses | Run SWE-bench | Benchy is benchmark-family agnostic and adds trust/recovery/UI |
| LangSmith / Braintrust | Tracing, judging, observability | They do not natively run sandboxed repo-level sweeps |
| Modal / E2B / Daytona | Sandboxes | Benchy uses them; it does not compete with them |
| Public leaderboards | Publish scores | Benchy is private regression infrastructure, not a leaderboard |
| Internal eval scripts | Ad-hoc, fragile | Benchy is stateful, resumable, auditable, and observable |

**The moat is trust:** verifier isolation, repeatability-aware verdicts,
denominator integrity, cost truth, and portable evidence. The agentic onboarding
and recovery layer is the usability multiplier around that moat.

---

## 7. Product principles

1. **Local-first, cloud-ready.** The same contracts work on one laptop and a
   multi-node deployment.
2. **Agents propose; deterministic gates dispose.** Agents handle the long tail;
   deterministic code handles the critical path.
3. **No silent exclusions.** A task that cannot be measured is excluded with a
   reason and evidence.
4. **A failure is a measurement only when it is reproducible.** Verifier
   instability is detected and disclosed.
5. **Every action is attributable.** Actor, reason, before/after, evidence.
6. **No retry-until-green.** Retries are bounded and disclosed.
7. **No secrets in sandboxes.** The gateway owns upstream credentials.
8. **Everything is content-addressed.** A result is a bundle you can recompute.
9. **Boring operations win.** One process locally; no Kubernetes until needed.
10. **No public leaderboard.** Private-by-default.

---

## 8. Success metrics

### Product

- Time from repo URL to first completed trial: **< 15 minutes** for a small task.
- Onboarding success rate on unseen open-source harnesses: **> 70%** without
  human intervention, **> 90%** with one human fix.
- Runs started per team per week: **> 3**.
- Repeat-run verdict agreement on healthy tasks: **> 95%**.
- Silent exclusions: **0**.
- Silent unknown-price costs displayed as known: **0**.
- Resume without repeating completed trials: **> 95%**.
- Known infra failures auto-recovered within retry budget: **> 90%**.

### Trust

- Every trial has evidence.
- Every exclusion has a reason.
- Every verdict is reproducible by re-running the verifier on the same
  artifacts.
- Every cost has a transcript; unknown price is explicit.
- Every agent action is traced and replayable.

### Business (later)

- Design partners: 5.
- Paying teams: 10.
- Gross margin positive after compute and support.
- No legal/licensing incident from benchmark content.

---

## 9. Non-goals

- A public benchmark leaderboard.
- A general-purpose LLM judge or observability platform.
- A custom sandbox or inference runtime.
- Multi-cloud on day one.
- Multi-tenant SaaS on day one.
- Agent-authored verifiers in v1.
- GUI automation for harnesses without a headless mode.
- “Never disrupts” as a guarantee. The guarantee is bounded recovery and no
  silent progress loss.

---

## 10. Brand architecture

- **Benchy** — the product and web experience.
- **evalops** — the measurement kernel and evidence format.
- **Benchy Engine** — the packaged evalops kernel.
- **Benchy Guardian** — the reliability/recovery subsystem.
- **Benchy Onboarding** — the harness discovery subsystem.
- **Benchy Cloud** — the future hosted/self-hosted team deployment.

Keep the `evalops` name in the engine, CLI compatibility, and evidence format.
Do not rename the kernel during v1; it would add migration cost for no user
benefit.
