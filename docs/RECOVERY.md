# Recovery runbook

Operator guide for worker crashes, lease expiry, node preemption, and run
recovery. It describes what Benchy does automatically, what you must check, and
the exact commands and output to expect.

The contract in one sentence: **a failure is detected, the blast radius is one
trial, progress is checkpointed when a worker is alive, every requeue or
exclusion is auditable, and no trial is silently dropped.** Mid-trial resume is
not implemented; see [Checkpoints](#5-checkpoints-and-mid-trial-resume).

---

## 1. What recovers automatically

| Event | Detected by | Automatic outcome |
|---|---|---|
| Worker process killed | restart: `Worker.recover()` reclaims leases held by this worker identity | non-terminal trials requeued as `LEASE_LOST`, run marked resumed, pending trials execute |
| Worker alive but stuck | heartbeat stops; `expire_leases()` on any worker tick | after `lease_ttl_s` the lease expires, trial requeued or excluded when the retry budget is spent |
| Node preempted from the CLI | `benchy nodes preempt` | live worker captures a `MID_TRIAL` checkpoint through a durable request; trial requeued as `NODE_LOST` |
| Worker died during preemption | preempt request deadline | outcome recorded as `EXPIRED`/`UNAVAILABLE`; trial requeued with "no checkpoint captured" |
| Controller died after the last trial finished | restart: `run_terminal()` + `maybe_finalize()` | report and evidence bundle written from durable state; completed trials are never re-executed |
| Corrupt or stale checkpoint | executor and startup validation | `checkpoint.rejected`, clean restart, disclosed in the report |

Retries are bounded by the run's frozen `retries.max_infra` (default 2). When
the budget is spent the trial is `DEAD` **with** exclusion evidence and a
`trial.excluded` event. `benchy ci` fails on any exclusion.

---

## 2. Sources of truth

Everything needed to recover is durable and local:

| Source | Location | Use |
|---|---|---|
| SQLite (WAL) | `$BENCHY_HOME/benchy.db` | runs, trials, attempts, leases, events, checkpoints |
| Event mirror | `$BENCHY_HOME/runs/<run_id>/events.jsonl` | append-only audit, survives DB projection bugs |
| Artifacts | `$BENCHY_HOME/artifacts/blobs/` | exclusion evidence, checkpoints, bundles |
| Report/bundle | `$BENCHY_HOME/runs/<run_id>/` + `recovery.bundle.path` | offline verification |

`BENCHY_HOME` defaults to `~/.benchy`. Set it explicitly if you run more than
one instance.

Inspect state without the API (the API is not required for recovery):

```bash
BENCHY_HOME=${BENCHY_HOME:-$HOME/.benchy}
python - "$BENCHY_HOME" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1] + "/benchy.db")
print("run_id | status | finished_at")
for row in c.execute("select run_id, status, finished_at from runs order by created_at desc limit 5"):
    print(" | ".join(str(x) for x in row))
print("trial_id | state | failure_class | excluded | attempts | exclude_reason")
for row in c.execute(
    "select trial_id, state, failure_class, excluded, attempts, substr(exclude_reason,1,60) "
    "from trials order by created_at limit 50"
):
    print(" | ".join(str(x) for x in row))
PY
```

Expected shape for a healthy finished run:

```text
run_id | status | finished_at
run_7fe6b0244aa39e41 | COMPLETED | 1794760073.8306537
trial_id | state | failure_class | excluded | attempts | exclude_reason
trial_9ac8e4da16ed7494 | VERDICT | NONE | 0 | 1 |
trial_2484b949dd0770e4 | VERDICT | NONE | 0 | 2 | INFRA_SANDBOX: planted OOM ...
```

A terminal run with `state=DEAD` must always show `excluded=1`, a failure class,
a non-empty `exclude_reason`, and `evidence` containing an `exclusion` hash.

Events are the audit trail. The ones that matter in recovery:

```bash
grep -E '"(run\.resumed|worker\.recovered|lease\.(acquired|expired|released)|trial\.(interrupted|requeued|excluded)|node\.(preempted|preempt_checkpoint)|checkpoint\.(created|accepted|rejected))"' \
  "$BENCHY_HOME/runs/<run_id>/events.jsonl"
```

---

## 3. Worker crash / restart

**Symptom:** the worker process disappeared (OOM killer, deploy, Ctrl-C,
machine reboot). The API may still answer; no trial progresses.

**What happens on the next start:** the worker reclaims every lease held by its
own `holder_id` (default `worker_local_1`) and requeues non-terminal trials with
`LEASE_LOST`. Leases held by *other* worker identities are left to TTL expiry,
so a second worker cannot steal live work. The run is marked resumed and its
pending trials are claimed normally.

**Confirm the outcome:**

```bash
# 1. Resume progress: restart the worker (benchy up supervises API + worker)
BENCHY_HOME=/path/to/home benchy up

# 2. What recovery did (rollup event, written on the run_worker stream)
python - "$BENCHY_HOME" <<'PY'
import json, sqlite3, sys
c = sqlite3.connect(sys.argv[1] + "/benchy.db")
for row in c.execute(
    "select data_json from events where run_id='run_worker' and kind='worker.recovered' "
    "order by seq desc limit 1"
):
    data = json.loads(row[0])
    print(json.dumps({k: data[k] for k in (
        "expired_leases", "revoked_leases", "resumed_runs",
        "requeued_trials", "excluded_trials", "stale_preempt_requests")}, indent=2))
PY
```

Expected output after a single-trial crash mid-run:

```json
{
  "expired_leases": 0,
  "revoked_leases": 1,
  "resumed_runs": 1,
  "requeued_trials": ["trial_9ac8e4da16ed7494"],
  "excluded_trials": [],
  "stale_preempt_requests": 0
}
```

Per run, the same facts are in `run.recovery.recovery_audit` and a
`run.resumed` event:

```json
{"reason": "worker startup recovery",
 "pending_trials": ["trial_9ac8e4da16ed7494"],
 "expired_leases": 0, "revoked_leases": 1,
 "requeued_trials": ["trial_9ac8e4da16ed7494"], "excluded_trials": []}
```

The trial's attempt count increments (`attempts: 2`) and the final verdict is
written by the new attempt. A trial that was terminal before the crash is never
re-executed.

**Idempotency:** recovery is safe to run twice. A second pass finds no live or
expired leases, writes no second exclusion, and does not re-emit checkpoint
verdicts.

---

## 4. Lease expiry (worker alive, trial stuck)

**Symptom:** a trial stays `RUNNING`/`PROVISIONING` far past its timeout, or
`lease.expired` appears with no restart.

Any worker tick calls `expire_leases()`:

1. leases with `expires_at < now` become `EXPIRED`;
2. the trial becomes `PENDING` (retryable) or `DEAD` + excluded (budget spent);
3. events `trial.interrupted`, `lease.expired`, plus `trial.excluded` with the
   evidence hash when the trial is terminal.

Expected output in the trial row after a retryable expiry:

```text
state=PENDING  failure_class=LEASE_LOST  excluded=0  attempts=1
exclude_reason=LEASE_LOST: worker heartbeat expired after 1 attempt(s)
```

After the budget is spent:

```text
state=DEAD  failure_class=LEASE_LOST  excluded=1  attempts=3
exclude_reason=LEASE_LOST: worker heartbeat expired; retry budget exhausted (3 attempt(s) > max_infra=2)
```

If the trial stays `RUNNING` after this, the worker that held it is still
running with a valid lease. Do **not** delete rows by hand; use pause/cancel or
`benchy nodes preempt` (below), which produce an auditable outcome.

Tuning knobs (environment, then restart the worker):

```bash
BENCHY_LEASE_TTL_S=60        # lease lifespan
BENCHY_HEARTBEAT_S=15        # heartbeat interval (must be < TTL/2)
BENCHY_MAX_WORKERS=4         # parallel trials per worker
```

---

## 5. Node preemption from the CLI (issue #24)

`benchy nodes preempt` runs in a **separate process** from the worker. It cannot
reach the live Docker/process sandbox directly. The fix is a durable handshake:

1. the CLI writes a `preempt_requests` row per affected trial;
2. the worker that owns the lease services it on its next tick and calls the
   executor's real checkpoint hook;
3. the CLI waits up to `--checkpoint-timeout` (default 10s) for a
   `DONE`/`FAILED`/`UNAVAILABLE` outcome;
4. the trial is requeued as `NODE_LOST` with an accurate reason: either
   "checkpoint … captured" or "no checkpoint captured (no live worker …)".

```bash
BENCHY_HOME=/path/to/home benchy nodes preempt node_local_1 \
  --reason "spot termination" --checkpoint-timeout 10
```

Expected output with a live worker:

```text
preempted node_local_1: requeued=1 excluded=0 checkpointed=1 failures=0 unavailable=0 mode=cooperative
  checkpointed trial_9ac8e4da16ed7494
  NODE_LOST requeued trial_9ac8e4da16ed7494
```

Expected output with **no** live worker (dead process, or a trial claimed but not
executing):

```text
preempted node_local_1: requeued=1 excluded=0 checkpointed=0 failures=0 unavailable=1 mode=cooperative
  no-checkpoint trial_9ac8e4da16ed7494: no live worker captured a checkpoint within 10s; the trial restarts from a clean environment
  NODE_LOST requeued trial_9ac8e4da16ed7494
  note: mid-trial resume is not implemented; a requeued trial restarts from a clean environment even when a checkpoint exists
```

Machine-readable form (`--json`) includes `checkpoint_mode`, `checkpointed`,
`checkpoint_failures`, `checkpoint_unavailable`, `requeued`, `excluded`,
`released_placements`, and `reason`.

Check the checkpoint and the audit events:

```bash
BENCHY_HOME=/path/to/home benchy handoff checkpoints <run_id>
```

```text
ckpt_5d0f2a8c1b44  trial=trial_9ac8e4da16ed7494  kind=MID_TRIAL
```

Events per trial:

```json
{"kind": "node.preempt_checkpoint", "data": {"outcome": "done", "checkpoint_id": "ckpt_5d0f2a8c1b44", ...}}
{"kind": "trial.requeued", "data": {"reason": "NODE_LOST: spot termination on node node_local_1; checkpoint ckpt_5d0f2a8c1b44 captured at attempt 1 (mid-trial resume is not implemented: restarting from a clean environment)", "checkpointed": true}}
{"kind": "action.preempt", "data": {"type": "REQUEUE", "checkpointed": ...}}
```

If the retry budget is already spent, the trial is excluded instead:

```text
preempted node_local_1: requeued=0 excluded=1 checkpointed=0 failures=0 unavailable=1 mode=cooperative
  NODE_LOST excluded trial_9ac8e4da16ed7494 (retry budget exhausted)
```

and `trial.excluded` carries the exclusion evidence hash. The run report then
shows `denominator.excluded=1` and `integrity.all_terminal_trials_have_evidence=true`.

**Ordering guarantee:** checkpoint → release placement/lease → requeue. A
fenced-out attempt that is still unwinding cannot write a verdict or overwrite
the new attempt's state: fences are tracked per `(trial, attempt)`.

---

## 6. Run-level recovery

Common operator actions, in the order to try them:

```bash
# Inspect (API-based; start `benchy up` first)
benchy run list --status RUNNING
benchy run show <run_id> --json
benchy run report <run_id> --format md

# Pause before maintenance; resume afterwards
benchy run pause  <run_id> --reason "maintenance window"
benchy run resume <run_id> --reason "maintenance complete"

# Retry one terminal trial (keeps the rest of the run untouched)
benchy run retry <run_id> --trial-id <trial_id> --reason "verifier rerun"

# Stop everything and write exclusions with evidence
benchy run cancel <run_id> --reason "operator stop"
```

Without the API, the equivalent pause/resume/cancel is a durable status write;
prefer the CLI so the event and actor are recorded.

**Run stuck in `RUNNING` with all trials terminal:** restart the worker once.
Startup finalizes any run where `run_terminal()` is true and a run has trials.
This is the same path that ran after the last trial; it is idempotent.

**Run `FAILED`:** the finalize path could not export/verify the bundle
(`recovery.bundle.errors`). The measurement is complete; fix the artifact or
bundle store, then `benchy run report`/`benchy verify` again.

**Run `CANCELLED`:** intentional. Excluded trials have
`failure_class=POLICY_BLOCKED`, evidence, and a reason.

---

## 7. No silent exclusions after restart

Every terminal-excluded trial must have all four:

1. `excluded=1`, a `failure_class` (never `NONE`), and a non-empty reason;
2. `evidence.exclusion` pointing at a blob that exists;
3. exactly one `trial.excluded` event with `failure_class`, `reason`, `evidence`
   and `source` (`lease_expiry`, `worker_restart`, `node_preempt`, …);
4. inclusion in the report denominator as `excluded` (not `scored`).

Verify from the report:

```bash
benchy run report <run_id> --format json | python -c '
import json,sys
r=json.load(sys.stdin)
print(json.dumps({
  "denominator": r["denominator"],
  "integrity": r["integrity"],
  "exclusions": [{"trial": e.get("trial_id"), "class": e.get("failure_class"), "reason": e.get("reason")} for e in r["exclusions"]],
}, indent=2))'
```

Expected integrity block:

```json
{
  "silent_exclusions": 0,
  "unknown_prices_are_known_zero": 0,
  "missing_evidence_trials": [],
  "all_terminal_trials_have_evidence": true
}
```

Strict gate (fails on any scored failure, exclusion, missing evidence, or
unverifiable bundle):

```bash
benchy ci <run_id>; echo "exit=$?"
```

Recovery is not "green" if any of these is false. Collect the run id, the
`worker.recovered` event, the `recovery_audit` block, and the report JSON.

---

## 8. Checkpoints and mid-trial resume

What a checkpoint is today:

- `TRIAL_BOUNDARY` — captured at the end of a trial / before an infra retry;
- `MID_TRIAL` (`resume_mode=checkpoint_only`) — captured by preemption from a
  live worker;
- each is an `fsdiff/1` artifact with a tree hash, env digest, manifest hash,
  and gateway transcript offset.

**Mid-trial resume is not implemented** (`docs/LIMITS.md`). A preempted or
crashed trial always **restarts from a clean environment** on its next attempt.
A captured `MID_TRIAL` checkpoint is evidence of progress and a restorable
snapshot for offline inspection, not a way to continue the agent's conversation.
The requeue reason says so explicitly.

Validate/restore inspection:

```bash
BENCHY_HOME=/path/to/home benchy handoff checkpoints <run_id> --trial-id <trial_id>
```

Invalid checkpoints fail closed: `checkpoint.rejected` with the digest mismatch,
no workspace trust, clean restart, and the restart is visible in the report.

---

## 9. Troubleshooting

| Symptom | Cause | Action |
|---|---|---|
| Every sandbox exec takes ~15s, `gateway.route_preflight_error: SandboxTimeout: command exceeded 15s` | the per-user process/thread count exceeds the process runtime's `ulimit -u 256`; bash cannot fork and retries | reduce the user's thread count, or use Docker mode. The trial still runs; this is a process-runtime limitation, not a run failure. |
| `database is locked` | long-running write in another process | retry after the tick; WAL + 30s busy timeout normally hides it |
| Trial stuck `PROVISIONING` after worker restart | lease still active under another `holder_id` | wait for TTL expiry (Section 4) or `benchy nodes preempt` that node |
| `preempted ... unavailable=1` with a worker that is running | the trial was between attempts (no live sandbox) | expected; the trial restarts clean with an explicit reason |
| Run `RUNNING` yet no worker | worker crashed and was not restarted | `benchy up`, then check `worker.recovered` |
| Bundle verification fails after recovery | artifact or bundle storage moved | restore the artifact store, then `benchy run report` / `benchy verify` |

Two workers on one home are not supported in v1. Run one worker per
`BENCHY_HOME`; use `benchy up` (it supervises both processes) rather than
starting a second worker by hand.

---

## 10. What to collect for an escalation

1. `benchy run show <run_id> --json` (or the sqlite rows from Section 2).
2. `$BENCHY_HOME/runs/<run_id>/events.jsonl` — especially `worker.recovered`,
   `lease.*`, `trial.*`, `checkpoint.*`, `node.preempt*`.
3. `recovery.recovery_audit` from the run.
4. `benchy run report <run_id> --format json` — denominator, exclusions,
   integrity.
5. The bundle path from `recovery.bundle.path`, and `benchy verify <bundle>`.
6. Worker/API logs around the restart.

Do not hand-edit `trials`, `leases`, or `runs` to "unstick" a run. Every manual
edit bypasses evidence and fencing; pause/cancel/preempt/retry exist to produce
an auditable state instead.
