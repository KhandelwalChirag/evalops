# 16 — MVP acceptance

**Status:** release gate for Phase 1
**Owner:** engineering
**Depends on:** [01-prd.md](01-prd.md), [14-roadmap-and-milestones.md](14-roadmap-and-milestones.md)

The MVP is the smallest complete Benchy: one hands-off run, local, visible,
recoverable, and verifiable.

---

## 1. Demo scenario

A user:

1. starts Benchy locally;
2. connects a public GitHub repo containing Aider;
3. lets onboarding inspect the repo and propose a harness manifest;
4. reviews the gates;
5. selects a 2-task Terminal-Bench subset;
6. selects one model endpoint;
7. reviews the plan and starts the run;
8. watches provisioning, agent execution, verification, and cost live;
9. sees one injected OOM recovered automatically;
10. opens the final report and evidence;
11. runs `benchy verify` independently.

No adapter code is written by the user.

---

## 2. Acceptance tests

### AC-1 — Local startup

- `benchy up` starts API, worker, and web.
- Web is reachable on localhost.
- No external service besides Docker is required.
- A default project exists.

### AC-2 — Repo onboarding

- User submits a repo URL and commit.
- The commit is resolved to a 40-hex SHA.
- The scanner produces an inventory.
- The onboarding agent proposes a manifest or fails with a precise reason.
- The probe sandbox has no secrets and no benchmark gold.

### AC-3 — Harness gates

- All required gates run.
- A failing gate shows logs and evidence.
- The agent can retry with the failure context.
- A manifest cannot freeze with a failed required gate.
- A frozen manifest is immutable.

### AC-4 — Benchmark and model selection

- A Terminal-Bench subset is selectable and deterministic.
- A model endpoint is configurable without a secret in the run spec.
- The plan shows cost/time/capacity and warnings.
- Unknown price is explicitly warned about.

### AC-5 — Run execution

- Each trial gets a fresh sandbox.
- The verifier runs in a separate sandbox.
- The gateway records all model calls.
- Artifacts are content-addressed.
- Events stream to the UI within 2 seconds.

### AC-6 — Recovery

- An injected OOM kills the agent sandbox.
- Guardian classifies `INFRA_SANDBOX`.
- The trial is retried in a fresh sandbox.
- The report shows the retry and the action.
- No completed trial is repeated.

### AC-7 — Verifier repeatability

- Each scored trial runs the verifier at least twice.
- A verifier that alternates PASS/FAIL is classified `VERIFIER_UNSTABLE`.
- The trial is excluded, not counted as a model failure.
- All verifier runs are in evidence.

### AC-8 — Cost truth

- The report shows tokens and calls.
- Unknown price is shown as unknown, not `$0.00` known.
- A token cap stops a runaway trial.
- Internal agent spend is separate from evaluated agent spend.

### AC-9 — Evidence

- A bundle is exported.
- `benchy verify` recomputes the manifest and artifacts.
- Tampering with one byte fails verification.
- The bundle contains no secrets.

### AC-10 — Security

- No Docker socket or host mount in the agent sandbox.
- No production key in the environment.
- Egress is denied by default or allowlisted.
- Metadata endpoints are blocked.
- Verifier cannot be influenced by agent workspace.

### AC-11 — Live UI

- Trial grid updates live.
- Terminal output is visible.
- Transcript and verifier output are inspectable.
- Exclusions are visible with reasons.
- Evidence is downloadable.

### AC-12 — CLI parity

- The same run can be started from the CLI.
- `--json` output is machine-readable.
- Exit code is nonzero on a failed measurement or failed verification.
- `benchy verify` works without the API.

---

## 3. Non-functional checks

| Check | Target |
|---|---|
| Time to first trial | < 15 min for the demo repo |
| Live update latency | < 2 s |
| Resume duplicate trials | 0 |
| Silent exclusions | 0 |
| Silent unknown price | 0 |
| Orphan containers after run | 0 |
| Evidence verification | 100% |
| Agent mutation of tests/verifiers | impossible |

---

## 4. Definition of done

- All ACs pass in CI.
- The demo is scripted and repeatable.
- The docs match the behavior.
- A new engineer can run the demo from a clean machine.
- The evidence bundle verifies on a different machine.
- No open P0/P1 security issue.

---

## 5. Out of scope for MVP

- Cline.
- Remote compute.
- Autoscaling beyond local capacity.
- Auth/multi-user.
- Postgres/S3.
- Billing.
- Public leaderboard.
- Mid-trial harness-native resume (only boundary resume unless the harness
  proves support).

---

## 6. Demo fixture

Use:

- **Harness:** Aider at a pinned commit.
- **Benchmarks:** 2 Terminal-Bench tasks with separate verifiers.
- **Model:** one OpenAI-compatible endpoint (or a fake server for CI).
- **Failure injection:** OOM in one trial.
- **Evidence:** bundle + verify.

If Aider is not ready, fall back to mini-swe-agent for the demo and keep Aider
as the next acceptance target. Do not fake Aider support.
