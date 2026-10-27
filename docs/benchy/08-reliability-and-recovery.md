# 08 — Reliability and recovery

**Status:** normative design
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md), [07-execution-and-scheduling.md](07-execution-and-scheduling.md)

The promise is not “the run never fails.” The promise is:

> **No silent progress loss. Every interruption is detected, checkpointed, and
> either resumed or disclosed. Unrecoverable failures are excluded, never
> laundered into a model result.**

---

## 1. Failure taxonomy

| Class | Meaning | Counts against model? | Default recovery |
|---|---|---|---|
| `MODEL_FAIL` | Agent ran; tests/verifier failed reproducibly | yes | none |
| `TASK_FLAKY` | Task/verifier is nondeterministic | no | exclude, disclose |
| `VERIFIER_UNSTABLE` | Verifier repeats disagree on same artifacts | no | exclude, disclose |
| `INFRA_ENV` | Image/install/network/disk environment | no | rebuild/retry |
| `INFRA_SANDBOX` | Container/OOM/exec/diff failure | no | recreate/retry |
| `INFRA_MODEL` | 429/5xx/timeout/endpoint | no | backoff/rotate/retry |
| `HARNESS_CRASH` | Harness exited without producing work | no, unless reproducible | retry, then exclude |
| `BUDGET_EXHAUSTED` | USD/token/wall-clock cap | no | pause/kill |
| `POLICY_BLOCKED` | Security/policy denial | no | escalate |
| `CHECKPOINT_FAILED` | Corrupt/incompatible checkpoint | no | restart clean, disclose |
| `LEASE_LOST` | Worker heartbeat lost | no | requeue |
| `NODE_LOST` | Node/VM disappeared | no | requeue |

Rules:

- A failure is `MODEL_FAIL` only when the verdict is reproducible.
- Every exclusion has a class, a reason, and evidence.
- Retries are bounded by `max_infra_retries` and attempt policy.
- “Retry until green” has no code path.

---

## 2. Guardian architecture

```
deterministic monitor
  → heuristic signals
    → optional LLM diagnosis (proposal-only)
      → recovery executor (typed actions)
        → event log / audit
```

### 2.1 Tier A — deterministic

Always runs first. No model calls.

- process exit codes
- OOM / killed
- disk/inode exhaustion
- 429/5xx
- timeout/hang
- image/build failure
- missing/empty transcript
- environment digest drift
- verifier timeout
- budget/token exhaustion
- lease expiry
- node heartbeat loss

### 2.2 Tier B — heuristics

Cheap, high-signal:

- all-pass or all-fail on a task
- retry-rate spike
- latency drift vs baseline
- tokens-per-trial drift
- verifier disagreement
- missing evidence
- cost per trial doubling

### 2.3 Tier C — LLM diagnosis

Triggered only when A/B cannot classify.

- consumes a compact digest, not raw logs
- can propose `ESCALATE` or `PROPOSE_RECIPE_PATCH`
- never executes an action
- never edits tasks/tests/verifiers/gold
- budgeted and traced

If the model is unavailable, the run continues under deterministic policy.

---

## 3. Recovery actions

| Action | Autonomy | Rule |
|---|---|---|
| `RESTART_TRIAL` | auto, bounded | retry budget |
| `REQUEUE` | auto, bounded | lease/infra |
| `REBUILD_ENV` | auto, bounded | from frozen recipe; new digest |
| `RAISE_TIMEOUT` | auto, bounded | policy ceiling |
| `QUARANTINE_TASK` | auto | reason required |
| `PAUSE` / `KILL` | auto | budget/safety |
| `ESCALATE` | auto | human queue |
| `PROPOSE_RECIPE_PATCH` | proposal only | gated/human |

Every action:

- has a unique id and idempotency key;
- records actor, reason, before/after, evidence;
- is visible in the automation audit;
- cannot mutate measurement material.

---

## 4. Checkpoints

### 4.1 Layers

| Layer | What it captures | v1 |
|---|---|---|
| Run | spec, plan, frozen refs | yes |
| Trial boundary | result, evidence, attempt | yes |
| Workspace | tar/patch/snapshot | yes for restart |
| Harness session | native session state | only if declared and gated |
| Gateway | transcript offset | yes |

### 4.2 Validity

A checkpoint is valid only when:

```text
checkpoint.env_digest == recipe.env_digest
checkpoint.manifest_hash == manifest.content_hash
```

A repair or manifest change produces a new digest. Old checkpoints are
**rejected**, not migrated.

### 4.3 Fail-closed rule

If a checkpoint is corrupt or incompatible:

1. emit `checkpoint.rejected` with the reason;
2. do not trust the workspace;
3. restart the trial from a clean environment;
4. disclose the restart in the report.

Never silently continue from a stale or corrupt state.

### 4.4 Resume semantics

- Completed terminal trials are skipped.
- In-flight trials are marked `INFRA_FAILED`/interrupted and re-run.
- The run config must match exactly (except `created_at`).
- The run resumes from the frozen spec.
- Budget spent so far is loaded from durable state.
- Quarantine state is restored.
- The report includes a recovery block.

### 4.5 Idempotency

- Trial attempt key: `(run_id, trial_id, attempt)`.
- Action key: `action_id`.
- Artifact key: content hash.
- A resumed worker never duplicates a completed terminal trial.
- A stale worker is fenced out.

---

## 5. SLOs

| Metric | Target |
|---|---|
| Terminal trials with evidence | 100% |
| Silent exclusions | 0 |
| Silent unknown-price costs | 0 |
| Resume without repeating completed trials | > 95% |
| Known infra failures auto-recovered within retry budget | > 90% |
| OOM/exit detection | < 30s |
| Hang detection | < 2 min |
| Lease expiry requeue | < 90s |
| Cost estimate accuracy | ±10% or explicit unknown |
| Repeat verdict agreement on healthy tasks | > 95% |

Measure these in the planted-failure suite and in real runs.

---

## 6. Incident runbook

### Controller crash

1. Worker leases expire.
2. Scheduler requeues non-terminal trials.
3. Startup reconciliation removes orphan containers for the run.
4. Resume loads completed trials and spent budget.
5. Report discloses interrupted trials.

### Node loss

1. Heartbeats stop.
2. Node marked offline.
3. Groups marked lost; containers destroyed if reachable.
4. Trials requeued with `NODE_LOST`.
5. Capacity decision may queue or exclude.

### Database corruption

1. Stop accepting new runs.
2. Preserve the last good backup and event JSONL.
3. Rebuild projections from events.
4. If events are lost, fail closed; do not invent state.

### Model provider outage

1. Classify `INFRA_MODEL`.
2. Backoff with jitter.
3. Rotate key/endpoint if configured.
4. Fallback model only if the run spec allows it; otherwise exclude.
5. Never silently change the measured model.

### Verifier instability

1. Repeat verifier on identical artifacts.
2. If disagreement, mark `VERIFIER_UNSTABLE`.
3. Exclude from score, include all runs in evidence.
4. Notify the user if the task is known flaky.

### Budget exhaustion

1. Token cap first, then USD, then wall clock.
2. Pause or kill per policy.
3. Emit `budget.*` and `action.*`.
4. Report the exact spend/tokens.

---

## 7. What “never disrupts” means

It does not mean zero failures. It means:

- the failure is detected;
- the blast radius is one trial or one group, not the run;
- progress is checkpointed;
- the retry is bounded and disclosed;
- a human can see exactly what happened;
- a corrupt state is never trusted.

---

## 8. Implementation contract

- `Guardian` consumes a digest and emits actions/proposals.
- `RecoveryExecutor` is idempotent and fence-aware.
- `CheckpointStore` validates digests and fails closed.
- `ResumeService` compares the frozen spec before continuing.
- Every recovery path emits events and appears in the audit.
- No recovery action can touch measurement material.

---

## 9. Acceptance

- Kill the controller mid-run; resume skips completed trials.
- Kill a worker; lease expiry requeues the trial.
- Inject an OOM; Guardian rebuilds and retries.
- Corrupt a checkpoint; the trial restarts and discloses.
- A flaky verifier is excluded, not counted as a model loss.
- Budget exhaustion stops the run with a reason.
- No orphan containers remain after recovery.
