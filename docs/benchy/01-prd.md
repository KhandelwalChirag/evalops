# 01 — Product requirements document (PRD)

**Status:** baseline for v1
**Owner:** product
**Depends on:** [00-product-brief.md](00-product-brief.md)

---

## 1. Personas

| Persona | Needs | Success looks like |
|---|---|---|
| **Agent engineer** | Test my harness against private tasks after a prompt/model change | One command, a clear delta, a link to evidence |
| **Harness maintainer** | Prove my harness is compatible and competitive | A reproducible scorecard and a conformance report |
| **Platform engineer** | Run many evaluations safely on shared infrastructure | Queue, quotas, isolation, audit, cost control |
| **Evaluator / auditor** | Trust the number and inspect the evidence | Bundles verify; exclusions have reasons; transcripts exist |
| **Engineering manager** | Know whether a release is better or worse | PR-ready report with confidence and cost |

---

## 2. The end-to-end journey

1. **Connect** a GitHub repo and commit.
2. **Scan** the repo; Benchy proposes a harness manifest.
3. **Gate** the manifest: install, headless boot, one task, gateway, clean exit.
4. **Choose** benchmarks and task subsets.
5. **Choose** models per benchmark.
6. **Plan** the run: tasks, recipes, cost, time, capacity, warnings.
7. **Run** locally or on remote workers.
8. **Watch** live: trials, terminal, transcripts, verifier, cost, recovery.
9. **Resume** automatically after crashes, or manually after pause.
10. **Verify** the evidence bundle and read the report.

---

## 3. Functional requirements

Requirements are numbered so tests and tickets can reference them.

### 3.1 Project and source

| ID | Requirement | v1 |
|---|---|---|
| PRJ-1 | A local project is created automatically on first run. | yes |
| PRJ-2 | A project can connect a GitHub repo by URL and exact commit. | yes |
| PRJ-3 | Private repos are supported via GitHub auth. | later |
| PRJ-4 | The repo commit is resolved to a 40-hex SHA and frozen in the run. | yes |
| PRJ-5 | The system records license and subdirectory metadata. | yes |

### 3.2 Harness onboarding

| ID | Requirement | v1 |
|---|---|---|
| ONB-1 | An onboarding agent explores the repo in a read-only probe sandbox. | yes |
| ONB-2 | The agent proposes a `HarnessManifest` and an evidence-backed report. | yes |
| ONB-3 | Required gates run deterministically and cannot be skipped. | yes |
| ONB-4 | A failed gate returns logs to the agent for bounded retries. | yes |
| ONB-5 | A deterministic scanner can produce a fallback manifest. | yes |
| ONB-6 | A human can review and edit a manifest before freezing. | yes |
| ONB-7 | The agent cannot edit tasks, tests, verifiers, or gold. | yes |
| ONB-8 | A harness with no headless mode is marked unsupported, not faked. | yes |

### 3.3 Benchmarks

| ID | Requirement | v1 |
|---|---|---|
| BEN-1 | A benchmark has an immutable version and content hash. | yes |
| BEN-2 | Terminal-Bench artifact mode is supported. | yes |
| BEN-3 | Patch-mode (SWE-bench style) is supported. | yes |
| BEN-4 | Custom local suites are supported. | yes |
| BEN-5 | Task subsets are deterministic and reproducible. | yes |
| BEN-6 | Benchmark provenance and license are recorded. | yes |
| BEN-7 | Shared-verifier tasks are rejected with a reason. | yes |

### 3.4 Models and cost

| ID | Requirement | v1 |
|---|---|---|
| MOD-1 | Models are registered per provider with endpoint and key reference. | yes |
| MOD-2 | A run can map different models to different benchmarks. | yes |
| MOD-3 | All model traffic goes through a per-trial gateway. | yes |
| MOD-4 | Transcripts, tokens, latency, and cost are recorded. | yes |
| MOD-5 | Unknown price is explicit and never rendered as `$0.00` known. | yes |
| MOD-6 | A token cap enforces budget when price is unknown. | yes |
| MOD-7 | Keys can be rotated and never enter the sandbox. | yes |

### 3.5 Planning and runs

| ID | Requirement | v1 |
|---|---|---|
| RUN-1 | A plan is produced before any container is created. | yes |
| RUN-2 | The plan includes cost/time estimates, capacity, and warnings. | yes |
| RUN-3 | A run spec is immutable and content-addressed. | yes |
| RUN-4 | Runs can be paused, resumed, cancelled, and retried. | yes |
| RUN-5 | Reusing a run id is refused. | yes |
| RUN-6 | A run can resume after a controller crash. | yes |
| RUN-7 | Completed trials are never re-executed on resume. | yes |
| RUN-8 | Runs record every exclusion with a reason. | yes |
| RUN-9 | Runs enforce a budget and a deadline. | yes |
| RUN-10 | Runs support multiple trials per task. | yes |

### 3.6 Execution

| ID | Requirement | v1 |
|---|---|---|
| EXE-1 | Each trial gets a fresh isolated sandbox group. | yes |
| EXE-2 | The verifier runs in a separate fresh sandbox. | yes |
| EXE-3 | Containers have CPU/memory/pids limits. | yes |
| EXE-4 | Containers have no host mounts or Docker socket. | yes |
| EXE-5 | Orphan containers are reconciled on startup. | yes |
| EXE-6 | Images are built once per content key (single-flight). | yes |
| EXE-7 | Local concurrency is capacity-aware. | yes |
| EXE-8 | Remote execution works through the same provider contract. | later |
| EXE-9 | Dynamic scale up/down is policy-driven. | later |

### 3.7 Guardian and recovery

| ID | Requirement | v1 |
|---|---|---|
| GUA-1 | Deterministic checks run before any LLM diagnosis. | yes |
| GUA-2 | OOM, timeout, rate limit, 5xx, disk, and digest drift are classified. | yes |
| GUA-3 | Recovery actions are typed and audited. | yes |
| GUA-4 | Retries are bounded and disclosed. | yes |
| GUA-5 | A task can be quarantined with a reason. | yes |
| GUA-6 | The LLM supervisor is proposal-only. | yes |
| GUA-7 | Checkpoint failure fails closed. | yes |
| GUA-8 | A lease prevents two workers owning one trial. | yes |

### 3.8 Evidence and reporting

| ID | Requirement | v1 |
|---|---|---|
| EVD-1 | Every artifact is content-addressed. | yes |
| EVD-2 | The manifest is hash-chained. | yes |
| EVD-3 | A portable bundle can be exported and verified. | yes |
| EVD-4 | The report shows denominator integrity and exclusions. | yes |
| EVD-5 | The report shows cost, tokens, and unknown-price calls. | yes |
| EVD-6 | The report shows recovery and automation audit. | yes |
| EVD-7 | A verifier can be repeated on identical artifacts. | yes |
| EVD-8 | Verdict disagreement is classified `VERIFIER_UNSTABLE`. | yes |

### 3.9 Web and CLI

| ID | Requirement | v1 |
|---|---|---|
| WEB-1 | Connect repo and start a run from the web. | yes |
| WEB-2 | Live run console with trial grid and event stream. | yes |
| WEB-3 | Live terminal and model transcript viewer. | yes |
| WEB-4 | Evidence and artifact viewer. | yes |
| WEB-5 | Pause/resume/cancel/retry actions. | yes |
| WEB-6 | Compare two runs. | yes |
| WEB-7 | Model and benchmark catalog pages. | yes |
| WEB-8 | Auth and multi-user projects. | later |
| CLI-1 | Full parity for run lifecycle. | yes |
| CLI-2 | `benchy verify` for bundles. | yes |
| CLI-3 | Machine-readable JSON output. | yes |
| CLI-4 | CI mode with exit codes. | yes |

---

## 4. v1 scope

### Included

- Local single-node deployment.
- Docker execution only.
- Harnesses: Aider, mini-swe-agent, OpenCode (Cline only if a documented
  headless CLI/SDK exists).
- Benchmarks: Terminal-Bench subset (artifact mode), one patch-mode suite,
  custom local suites.
- One model provider: OpenRouter or NVIDIA NIM.
- Onboarding agent + deterministic gates.
- Run planner, scheduler, queue, leases, resume.
- Guardian: deterministic checks + typed recovery + proposal-only LLM.
- Evidence bundles, verifier repeats, reports.
- Live local web app.
- CLI + JSON output.

### v1.1

- Cline if headless.
- One remote compute provider (Modal or Nebius).
- Remote node agent + autoscaling.
- Multi-model sweeps.
- GitHub Action / CI mode integration.
- Cost dashboard.

### v2

- Postgres + S3.
- Auth, projects, roles, retention.
- Multi-tenant isolation.
- GitHub App, PR comments.
- Billing/credits or BYOC.
- Benchmark provenance registry and licensing workflow.
- Signed evidence bundles.

### Out of scope

- Public leaderboard.
- General LLM observability/judging.
- Custom sandbox runtime.
- Multi-cloud before one remote provider.
- Agent-authored verifiers.
- GUI automation for non-headless harnesses.

---

## 5. Non-functional requirements

| Area | Requirement |
|---|---|
| Performance | First trial starts within 10 minutes of a plan for small tasks |
| Performance | Event stream delivers updates within 2 seconds |
| Reliability | No silent progress loss; resume is idempotent |
| Reliability | 100% of terminal trials have a result and evidence refs |
| Security | No production secret enters an agent sandbox |
| Security | Egress denied by default; allowlist when required |
| Security | Verifier cannot be influenced by agent workspace |
| Observability | Every action, trial, and model call is traceable |
| Maintainability | One schema source; generated TS client; contract tests |
| Portability | Local Docker first; remote providers behind one interface |
| Cost | Budget and token caps enforced; unknown price explicit |

---

## 6. Acceptance criteria

v1 is accepted when [16-mvp-acceptance.md](16-mvp-acceptance.md) passes:

- A repo URL becomes a gated harness manifest.
- A 2-task Terminal-Bench subset runs on one model.
- The live UI shows provisioning, agent output, verification, and cost.
- An injected OOM is recovered.
- The run produces a verified evidence bundle.
- `benchy verify` succeeds independently.
- No secret appears in the sandbox or bundle.
- No exclusion is silent.

---

## 7. Open product questions

Tracked in [17-open-questions.md](17-open-questions.md), including:

- Cline headless support.
- Benchmark licensing before hosted public runs.
- Whether v1 ships with one or two model providers.
- Whether auth is GitHub OAuth or GitHub App first.
- How much of the onboarding manifest is auto-approved vs human-reviewed.
