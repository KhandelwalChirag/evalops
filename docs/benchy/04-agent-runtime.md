# 04 — Agent runtime

**Status:** normative design
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md)

Benchy is an agentic-era product. It should use frontier coding agents for the
work they are genuinely good at — understanding unfamiliar repos, diagnosing
novel failures, summarizing trajectories — while keeping the measurement path
deterministic and auditable.

The governing rule:

> **Agents discover, diagnose, and propose. Deterministic gates and typed
> executors apply.**

---

## 1. Why not a free-roaming agent

A free-roaming agent with shell access to the control plane creates four
unacceptable risks:

1. it can mutate the measurement (tasks, tests, verifiers, gold, scores);
2. it can leak credentials or tenant data;
3. its failures are hard to reproduce and audit;
4. its cost and blast radius are unbounded.

Instead, an agent is a **bounded program with a model inside**: typed tools,
explicit budgets, sandboxed execution, structured output, and a proposal gate.

---

## 2. AgentSpec

Every agent is declared, versioned, and reviewable.

```yaml
schema_version: 1
name: harness-onboarding
version: "1.0.0"
purpose: >
  Inspect a repository and propose a HarnessManifest that can run the harness
  headlessly under a benchmark task.
model_policy:
  primary: frontier-coding
  fallbacks: [cheaper-coding, none]
  temperature: 0
  max_output_tokens: 8000
tools:
  - fs.list
  - fs.read
  - fs.stat
  - shell.run
  - git.clone
  - git.diff
  - http.get
  - manifest.propose
  - report.finish
budgets:
  max_steps: 40
  max_tool_calls: 80
  max_tokens: 150000
  max_cost_usd: 2.00
  max_wall_clock_s: 600
permissions:
  network: allowlist
  secrets: none
  repo_write: false
  write_paths: ["/proposal/**"]
output_schema: HarnessManifestDraft
stop_conditions:
  - schema_valid
  - gate_passed
  - budget_exhausted
  - repeated_tool_call
  - unsafe_action
```

Rules:

- `AgentSpec` is content-addressed and frozen for a run.
- Changing a prompt, tool, model policy, or budget creates a new version.
- The model cannot change its own spec, tools, or budget.
- The agent cannot call a tool not in the spec.

---

## 3. Tools

Tools are the only way an agent affects the world. Each tool has:

- a JSON schema for input and output;
- a timeout;
- a resource limit;
- a policy check;
- an audit event;
- a redaction rule.

### v1 tool set

| Tool | Purpose | Sandbox | Notes |
|---|---|---|---|
| `fs.list` | List a directory | probe | Path confined to repo/proposal |
| `fs.read` | Read a text file | probe | Size limit, binary refusal |
| `fs.stat` | File metadata | probe | |
| `shell.run` | Run a command | probe | Allowlist, timeout, no secrets |
| `git.clone` | Clone repo at commit | probe | Network allowlist |
| `git.diff` | Show workspace diff | probe | |
| `http.get` | Fetch docs | probe | Allowlist, no auth |
| `manifest.propose` | Emit a harness manifest draft | control | Schema validated |
| `report.finish` | End the episode with a report | control | Required |

### Explicitly absent

- `fs.write` outside `/proposal`
- `task.edit`
- `test.edit`
- `verifier.edit`
- `gold.read`
- `score.write`
- `secret.read`
- `docker.sock`
- `controlplane.exec`

The absence is the security boundary. A prompt injection cannot grant a verb
that does not exist.

### Command policy

`shell.run` is deny-by-default with an allowlist of prefixes and a denylist of
dangerous patterns. The probe sandbox has:

- no production credentials;
- no benchmark gold data;
- no host mounts;
- no Docker socket;
- network only to GitHub and package registries (configurable);
- CPU/memory/disk/time limits;
- disposable filesystem.

Commands that mutate the host, install kernel modules, or access cloud metadata
are blocked.

---

## 4. Proposal contract

Agents emit typed proposals. A proposal is not an action; it is a request for a
deterministic decision.

```json
{
  "schema_version": 1,
  "proposal_id": "prop_...",
  "agent_run_id": "agent_...",
  "kind": "HARNESS_MANIFEST",
  "payload": { "...": "..." },
  "confidence": 0.82,
  "evidence": ["sha256:..."],
  "unresolved": ["exact flag for benchmark mode"],
  "idempotency_key": "...",
  "created_at": 0.0
}
```

Proposal kinds:

| Kind | Produced by | Applied by |
|---|---|---|
| `HARNESS_MANIFEST` | Onboarding | Manifest gate/freeze |
| `RECIPE_PATCH` | Repair | Human or gated pipeline |
| `DIAGNOSIS` | Repair | Human/UI only |
| `REPORT_SUMMARY` | Report analyst | UI/report only |
| `TASK_CANDIDATE` | Benchmark author (later) | Human review |

### Gate contract

A gate is deterministic code. It receives the proposal and returns:

```json
{
  "gate_id": "headless_boot",
  "required": true,
  "status": "pass" | "fail" | "skip",
  "detail": "...",
  "evidence": "sha256:...",
  "duration_s": 3.2
}
```

A proposal may be frozen only when all required gates pass. Gates cannot be
skipped by the agent, and a manifest cannot opt out of required gates.

---

## 5. Runtime lifecycle

```
QUEUED
  → RUNNING
      → model step
      → tool call
      → observation
      → repeat until stop condition
  → SUCCEEDED | FAILED | BUDGET_EXHAUSTED | BLOCKED
  → proposal stored
  → gate evaluation
  → accept | retry | escalate
```

Every step emits an `agent.*` event:

- model request (provider, model, prompt hash, token budget)
- tool call (name, input hash, duration)
- tool result (status, output hash)
- decision (next step)
- budget update
- final proposal

Prompt and response bodies are stored as artifacts (redacted), referenced by
hash. Events stay small.

---

## 6. Model routing

Model choice is policy, not code.

| Agent task | Default class | Fallback |
|---|---|---|
| Repo exploration / manifest proposal | frontier coding model | cheaper coding model → deterministic scanner |
| Failure diagnosis | frontier reasoning model | cheaper model → no diagnosis |
| Log clustering / summarization | cheap fast model | deterministic rules |
| Report narrative | cheap model | template |

Rules:

- Temperature 0 for structured decisions.
- Structured outputs validated against a schema; invalid output is a failure,
  not a best-effort parse.
- Provider fallback is explicit and recorded.
- The evaluated harness's model is **not** used for Benchy's internal agents
  unless the user explicitly configures it.
- Internal agent spend is metered separately from the run's agent spend.

---

## 7. Failure containment

| Failure | Detection | Mitigation |
|---|---|---|
| Invalid JSON/schema | Validator | Retry once with validator error, then fail |
| Hallucinated CLI flag | Headless gate | Retry with `--help` evidence, then escalate |
| Tool loop | Repeated `(tool, input)` hash | Stop, escalate |
| Excessive tool calls | Budget | Stop, preserve trace |
| Token/cost blowup | Budget | Kill episode, preserve trace |
| Unsafe command | Command policy | Block, record, escalate |
| Prompt injection | Untrusted content + no secrets + tool limits | Sandbox, deny-by-default |
| Model outage | Timeout/5xx | Fallback model/provider |
| Provider rate limit | 429 | Backoff, fallback, then fail |
| Non-deterministic proposal | Two runs differ | Cache, diff, confidence threshold |
| Wrong diagnosis | Evidence required | Proposal-only; gates/humans decide |

### Blast-radius rules

1. No production secret in a probe sandbox.
2. No benchmark gold in a probe sandbox.
3. No writes outside `/proposal`.
4. No network except allowlist.
5. No control-plane credentials.
6. No agent-created actions; only proposals.
7. A circuit breaker per agent run and per task.
8. Kill switch per project and per run.

---

## 8. Agent roster

### 8.1 Onboarding Agent

**Input:** repo URL + commit + benchmark family hint.
**Output:** `HarnessManifestDraft` + evidence.
**Tools:** fs, shell, git, http, manifest.propose.
**Budget:** 40 steps, 10 minutes, $2.

See [05-harness-onboarding.md](05-harness-onboarding.md).

### 8.2 Repair Agent

**Input:** failed gate report or failed trial digest + logs.
**Output:** `DIAGNOSIS` or `RECIPE_PATCH` proposal.
**Tools:** read-only evidence, docs, recipe schema.
**Budget:** 20 steps, 5 minutes, $1.

It cannot apply a patch. A patch is a proposal that goes through the recipe
gate and, by default, human review.

### 8.3 Report Analyst

**Input:** run summary, error clusters, CTRF results, transcripts.
**Output:** `REPORT_SUMMARY` (read-only).
**Tools:** read-only evidence.
**Budget:** 15 steps, $0.50.

It may explain failures and suggest next experiments. It cannot change scores.

### 8.4 Benchmark Author (later)

**Input:** a repo with tests.
**Output:** `TASK_CANDIDATE` proposal.
**Rule:** human review and task health gates are mandatory. No agent-authored
verifier enters a scored run automatically.

---

## 9. Agent evaluation

We must evaluate our own agents.

### Planted-failure suite

- broken dependency
- flaky test
- container OOM
- egress denial
- mutated test file
- gold commit in git history
- non-deterministic harness
- disk exhaustion
- model 5xx storm
- missing headless flag

### Metrics

- detection rate
- false-positive rate
- repair success rate
- time to repair
- cost per repair
- escalation quality

### Acceptance for v1

- Onboarding detects at least 8/10 planted failures.
- False-positive repair proposals are below 10%.
- Every failure is either repaired, excluded with a reason, or escalated.
- No agent action mutates a task/verifier/gold artifact.

---

## 10. Observability

The UI must show an **Agent Trace**:

- steps and tool calls
- model and provider
- token/cost per step
- prompt/response artifacts
- proposal diff
- gate results
- retry/escalation reasons

Traces are content-addressed and replayable. A user can download them.

---

## 11. Implementation contract

- One `AgentRuntime` interface; PydanticAI is an implementation detail.
- Tools are registered by name with schemas and policies.
- Every step emits an event.
- Every proposal is schema-validated.
- Every gate is deterministic and tested.
- Budgets are enforced by the runtime, not by prompt text.
- The probe sandbox is a separate execution domain from the control plane.

---

## 12. Acceptance

- An agent cannot call a tool outside its spec.
- An agent cannot write outside `/proposal`.
- An agent cannot read secrets or gold.
- A malformed proposal fails closed.
- A model outage falls back or escalates; it does not block the run.
- The planted-failure suite runs in CI.
