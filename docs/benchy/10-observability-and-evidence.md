# 10 — Observability and evidence

**Status:** normative design
**Owner:** engineering
**Depends on:** [03-domain-model.md](03-domain-model.md)

Benchy must answer, at any moment and after the fact:

- What is running?
- What happened?
- Why did it fail?
- What did it cost?
- Can I prove the result?
- Can I reproduce it?

---

## 1. The event store is the truth

Every meaningful fact is an event:

- run and trial state transitions
- attempts
- sandbox creation/destruction
- leases and heartbeats
- checkpoints
- model calls (metadata, not raw prompt)
- verifier runs
- evidence writes
- actions and proposals
- budget changes
- policy denials
- agent steps

Events are:

- append-only
- monotonically sequenced per run
- fsynced
- secret-free
- small (payloads/artifacts referenced by hash)
- replayable

The UI and reports are projections. If a projection is deleted, it can be
rebuilt.

---

## 2. Event taxonomy

```
run.started
run.planned
run.resumed
run.paused
run.finished
run.failed
run.disk_warning
run.disk_blocked

trial.created
trial.state
trial.attempt
trial.result
trial.excluded
trial.interrupted

sandbox.created
sandbox.ready
sandbox.destroyed
sandbox.stats
sandbox.oom

node.registered
node.heartbeat
node.draining
node.offline

lease.acquired
lease.heartbeat
lease.expired
lease.released

checkpoint.created
checkpoint.rejected

health.gate
health.result

budget.update
budget.killed

verifier.started
verifier.repeat
verifier.result
verifier.unstable

evidence.put
evidence.manifest
evidence.verify

action.proposed
action.approved
action.executing
action.succeeded
action.failed
action.rejected

agent.started
agent.step
agent.tool
agent.proposal
agent.finished
agent.budget_exhausted
agent.blocked

onboarding.clone
onboarding.scan
onboarding.proposal
onboarding.gate
onboarding.frozen
onboarding.rejected

policy.denied
```

---

## 3. Traces

Use OpenTelemetry across:

- API request
- run plan
- trial execution
- sandbox create/exec/destroy
- gateway call
- verifier run
- agent step

Trace context is propagated into worker jobs and sandbox metadata where
possible. The UI links a trial to its trace.

Minimum attributes:

- `benchy.run_id`
- `benchy.trial_id`
- `benchy.task_id`
- `benchy.model_id`
- `benchy.node_id`
- `benchy.attempt`
- `benchy.failure_class`

---

## 4. Metrics

### Execution

- queue depth and age
- trials started/completed/failed/excluded
- trial latency p50/p95
- sandbox create time
- image build time
- verifier time

### Reliability

- infra failure rate by class
- retry rate
- recovery success rate
- lease expiry rate
- orphan container count
- checkpoint reject rate

### Trust

- verifier disagreement rate
- exclusion rate by class
- unknown-price call count
- evidence verify failures
- tamper events

### Cost

- USD per trial
- tokens per trial
- cost per task
- explicit cost status: `KNOWN`, `KNOWN_FREE`, or `UNKNOWN`
- unknown-price spend (calls and their token counts)
- budget caps and remaining prompt/completion tokens
- agent (internal) spend vs evaluated agent spend

### Agent

- onboarding success rate
- repair success rate
- false-positive rate
- steps/tokens/cost per episode

---

## 5. Logs

- Structured JSON (structlog).
- Request/trial/trace ids.
- Redaction rules for keys, headers, prompts.
- Retention per project.
- Long logs are stored as artifacts; the event references the hash.

---

## 6. Live stream

The web uses SSE:

```
event: trial.state
id: 142
data: {"run_id":"run_...","trial_id":"trial_...","from":"RUNNING","to":"COLLECTING"}

event: sandbox.log
data: {"trial_id":"...","chunk":"...","seq":12}
```

Rules:

- SSE is one-way; actions use REST.
- WebSocket only for interactive terminal attach.
- Backpressure: drop/aggregate high-volume logs; never block the worker.
- Reconnect with `Last-Event-ID`.
- The API can replay from the event store.

---

## 7. Evidence bundle

A run produces a portable bundle:

```
bundle/
  manifest.json
  events.jsonl
  verification.json
  artifacts/
    <sha256>
  report.md
  report.json
  report.html
```

`manifest.json` includes:

- run id, spec hash, config
- harness manifest hash
- benchmark digest
- **build identity**: the submitting build and the executing build (git sha,
  version, pid, import time) and whether they are the same build
- artifact list with names, sizes, hashes
- summary, audit, recovery
- created_at
- digest over the manifest payload

`report.json` carries the same block twice, where its readers already look:
`run.build` in the sealed run and `config.build` (the executing build) with
`config.build_consistent`. `verify` proves the bytes are intact; it says nothing
about *which* code produced them, so the bundle must name that code itself. A
bundle whose `build_consistent` is `false` was submitted by one build and
finalised by another — `compare` refuses it, because a mixed-code measurement is
not one number.

`verification.json` includes:

- recomputed hashes
- missing/mismatched artifacts
- verifier repeats
- signature status (later)

### Verification

`benchy verify <bundle>`:

1. parse manifest;
2. recompute manifest digest;
3. recompute every artifact hash;
4. check sizes;
5. check events file presence;
6. check verifier repeats agree;
7. return nonzero on any mismatch.

Anyone can run it without the original database or service.

---

## 8. Replay and reproduction

- Events can be replayed into projections.
- Agent traces can be replayed step by step.
- Verifier repeats can be re-run on the same artifacts.
- A run can be re-executed from the frozen spec.
- A bundle includes the command to reproduce.

Reproduction is not guaranteed to produce the same model output; it is
guaranteed to use the same environment, task, harness, model id, and verifier
contract, and to disclose differences.

---

## 9. Retention and redaction

- Local default: keep everything under the run directory.
- Cloud default: configurable (e.g., 30/90 days).
- Evidence bundles are immutable.
- Prompts/transcripts may contain sensitive code; access is project-scoped.
- Secrets are never stored.
- Redaction is applied to logs and events; artifacts may contain code by
  design and are access-controlled.

---

## 10. Implementation contract

- One `EventStore` interface; SQLite and Postgres implementations.
- One `ArtifactStore` interface; local FS and S3 implementations.
- One `Trace` interface; OpenTelemetry implementation.
- SSE endpoint reads from the event store, not from memory.
- Every artifact write goes through the store and returns a hash.
- Every report is generated from projections, not ad-hoc queries.

---

## 11. Acceptance

- A run can be reconstructed from its events.
- A bundle verifies on a machine without the database.
- The live UI shows state within 2 seconds.
- Unknown price is visible in report/JSON/HTML.
- Verifier repeats are visible.
- A deleted projection can be rebuilt.
- No secret appears in any event, log, report, or bundle.
