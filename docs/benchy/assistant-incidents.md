# Assistant incident copilot

**Status:** implemented (T7 backend; OSS-003 UI, approval audit, trace viewer)
**Base path:** `/api/v1/assistant`
**Consumers:** the run detail UI (T3), CLI/SDK integrations, and operators

The incident copilot asks the **selected setup assistant** (Claude Code, Codex,
OpenCode, or the builtin OpenAI-compatible endpoint) to diagnose a live or
completed run. It is **proposal-only by construction**:

- it cannot execute a repair, pause/cancel a run, edit a task, edit a verifier,
  change a score, or mutate a measurement;
- it recommends only action types that already exist in `ActionType`;
- every recommendation is stored for human review, and execution remains on the
  existing run-actions API;
- an unavailable, invalid, or low-confidence assistant response falls back to
  deterministic Guardian signals instead of inventing a cause.

It reuses T4's adapters, selection/resolution rules, and budgets. See
[assistant-setup.md](assistant-setup.md) for the underlying assistant contract.

---

## 1. Lifecycle

```
POST /assistant/incidents              build context -> one assistant call -> persist
GET  /assistant/incidents/{id}         full incident + bounded context + trace ref
GET  /assistant/incidents?run_id=...   recent incidents for a run (compact list)
```

The response is a durable `AssistantIncident` plus an `AgentRun` and a
content-addressed JSON trace artifact. The incident also appends one
`assistant.incident` event to the run event log. `executed_actions` is always
`[]`; `proposal_only` is always `true`.

### Request

```http
POST /api/v1/assistant/incidents
Content-Type: application/json
Idempotency-Key: optional-replay-key

{
  "run_id": "run_...",
  "trial_id": "trial_...",             // optional
  "task_id": "task-...",               // optional
  "assistant_harness": "builtin",      // optional: claude-code|codex|opencode|builtin|deterministic
  "model": "gpt-...",                  // optional hint
  "base_url": "https://.../v1",        // optional hint
  "focus": "why did the verifier disagree?"  // optional, max 1000 chars
}
```

`assistant_harness` is optional. When omitted, selection follows T4's normal
precedence (explicit options, `BENCHY_SETUP_ASSISTANT`, builtin endpoint
catalog, then deterministic). Passing `"deterministic"` explicitly forces the
deterministic fallback without calling a model. `model` and `base_url` are
hints for the builtin endpoint; CLI harnesses still use their own
authentication store.

`trial_id` must belong to `run_id`. `task_id` must be part of the run. A
mismatch returns a `404`/`422` problem response; it never diagnoses the wrong
unit.

### Response

```json
{
  "incident_id": "inc_...",
  "project_id": "proj_...",
  "run_id": "run_...",
  "trial_id": "trial_..." ,
  "task_id": "task-...",
  "status": "PROPOSED",
  "mode": "assistant",
  "proposal_only": true,
  "assistant": {
    "kind": "builtin",
    "selected": "builtin",
    "label": "builtin:gpt-...",
    "available": true,
    "used": true,
    "status": "ok",
    "error": "",
    "prompt_tokens": 1234,
    "completion_tokens": 321,
    "cost_usd": 0.0042
  },
  "diagnosis": {
    "summary": "...",
    "severity": "warning",
    "likely_cause": "...",
    "evidence": ["trial:trial_... failure_class=VERIFIER_UNSTABLE", "..."],
    "recommended_actions": [
      {
        "type": "QUARANTINE_TASK",
        "task_id": "task-...",
        "reason": "verifier repeats disagree on identical artifacts",
        "confidence": 0.78
      }
    ],
    "needs_human": true,
    "confidence": 0.78,
    "next_checks": ["..."]
  },
  "filtered_actions": [],
  "context_summary": {
    "trials": 4,
    "terminal": 4,
    "scored": 3,
    "excluded": 1,
    "failure_classes": {"VERIFIER_UNSTABLE": 1},
    "guardian_codes": ["VERIFIER_DISAGREEMENT"],
    "issue_codes": ["EXCLUDED_TRIAL"],
    "event_kinds": ["trial.result", "health.gate"]
  },
  "context": { "...bounded, redacted context..." },
  "agent_run_id": "agent_...",
  "trace_sha": "sha256...",
  "error": "",
  "executed_actions": [],
  "created_at": 1760000000.0
}
```

`status` is one of:

| status | Meaning |
|---|---|
| `PROPOSED` | The selected assistant returned a grounded, valid diagnosis at or above the confidence threshold. |
| `FALLBACK` | No assistant was available, the response was invalid, it cited no evidence, or confidence was below `0.5`. The diagnosis is deterministic and grounded in Guardian/system signals. |

`mode` is `assistant` for `PROPOSED` and `deterministic` for `FALLBACK`.

List responses return compact items (no full `context`) with `items` and
`next_cursor`.

### Errors

- Unknown run/trial/incident: `404` problem+json.
- Trial does not belong to the run, or trial/task mismatch: `404`/`422`.
- Invalid body (for example an unknown `assistant_harness`): `422`.
- Assistant unavailable: still `201` with `status="FALLBACK"`, an actionable
  `assistant.error` (for example "CLI is not installed", "builtin assistant is
  not configured", or HTTP failure detail), and a deterministic diagnosis. The
  API does not fake a model diagnosis.

### Approval

There is deliberately **no copilot execute/approve endpoint**. A human reviews
the incident and, if they choose to act, calls the existing run-action API:

```http
POST /api/v1/runs/{run_id}/actions
{
  "type": "RESTART_TRIAL",
  "trial_id": "trial_...",
  "reason": "approved incident inc_...",
  "actor": "operator@example.com",
  "incident_id": "inc_..."
}
```

`actor` and `incident_id` are optional additive fields. When `incident_id` is
present the action must match a stored recommendation from that incident
(same type and, when specified, the same trial/task target); unknown or
mismatched approvals are refused with `422`, and an incident from another run
is `404`. The action row records the self-asserted approver as
`actor.id`, and its payload records
`source="incident_approval"` plus `approved_incident_id`. The local API has no
login, so the name is an audit assertion, not an authenticated identity.

The current human action route supports `RETRY_TRIAL`/`RESTART_TRIAL` and
`QUARANTINE_TASK`; pause/resume/cancel are separate run routes. `REBUILD_ENV`,
`RAISE_TIMEOUT`, `ESCALATE`, and `PROPOSE_RECIPE_PATCH` remain available to the
deterministic Guardian/handoff repair policy (or human review of the proposal),
not to an automatic copilot action. This keeps approval outside the model path.

A rejection is recorded explicitly without executing anything:

```http
POST /api/v1/assistant/incidents/{incident_id}:reject
{ "reason": "not the right repair", "actor": "operator@example.com" }
```

The response is `{decision: "REJECTED", proposal_only: true,
executed_actions: []}` and an `assistant.incident.rejected` run event records
the reviewer, reason, and timestamp.

`GET /assistant/incidents/{incident_id}` returns the incident plus derived
`approvals` (linked run actions, with `actor`, `action_id`, `status`, and
`reason`) and `rejections` (review events). The incident row itself is never
mutated: `proposal_only` stays `true` and `executed_actions` stays `[]`.

### Trace

```http
GET /api/v1/assistant/incidents/{incident_id}/trace
```

Returns a read-only view of the stored trace artifact: the redacted prompt
(character count and SHA-256), bounded context, agent steps/tool calls, budget
limits and observed tokens/cost, the redacted assistant response, the stored
diagnosis, and an explicit `redactions` list (`secret`, `truncated`,
`sensitive_event`). The trace view has no execute route.

---

## 2. Bounded, redacted context

The assistant receives one JSON context object, not raw logs or transcripts:

| Section | Contents | Cap |
|---|---|---|
| `run` | run id/status/timestamps, harness, benchmark versions, model ids, task ids, budget/labels | lists truncated |
| `denominator` | trials, terminal, scored, passed, failed, errors, excluded, in-flight, state counts | exact counts |
| `failure_classes` | non-`NONE` failure class counts | all classes |
| `exclusions` | trial/task, failure class, redacted reason | 20 |
| `selected_trial` / `selected_task` | the focused trial/task summary, evidence ref names, verifier repeats | 15 trials per task |
| `guardian` | Tier B signals, persisted Guardian actions, deterministic proposal summary | 20 signals / 20 actions |
| `recent_events` | last events with kind, seq, ts, actor, redacted data | 30 events from the last 200 |
| `verifier_snippets` | verifier confidence/agreement/detail and bounded repeat output tails | 3 trials × 2 repeats × 1500 chars |
| `report_excerpt` | report denominator, cost, integrity, verification, recovery | 4000 chars |
| `recovery_audit` | retries/restarts/requeues/quarantines/escalations/timeouts/bundle | selected keys |
| `system_health` | issues relevant to this run plus global worker/docker/capacity/model issues | 15 |

Raw `sandbox.log`, model request/response, transcript, and verifier-output
events are never copied into the context; they are represented by an
`omitted` note plus event kind counts.

Every string is passed through T4's credential scrubbing (`sk-...`, `ghp_...`,
`AKIA...`, private-key blocks, bearer tokens, userinfo/query secrets). A mapping
key that looks secret-bearing (`API_KEY`, `TOKEN`, `SECRET`, `PASSWORD`,
`CREDENTIAL`, provider names) has its value replaced with `<redacted>` even if
the value pattern is unknown. The final serialized context is capped at
**80,000 characters**. The prompt/output budgets remain T4's
`AssistantLimits` (40k prompt tokens, 8k completion tokens, 120k output chars,
120s/180s wall clocks by default).

## 3. Response schema and validation

The prompt carries `INCIDENT_RESPONSE_SCHEMA` from `benchy/assistant_ops.py`.
The assistant must return exactly one object:

```json
{
  "summary": "short diagnosis",
  "severity": "critical|warning|info",
  "likely_cause": "grounded explanation",
  "evidence": ["short evidence citation", "..."],
  "recommended_actions": [
    {
      "type": "RESTART_TRIAL|REQUEUE|REBUILD_ENV|QUARANTINE_TASK|RAISE_TIMEOUT|ESCALATE|PROPOSE_RECIPE_PATCH",
      "reason": "why",
      "confidence": 0.0,
      "trial_id": "optional",
      "task_id": "optional"
    }
  ],
  "needs_human": true,
  "confidence": 0.0,
  "next_checks": ["short check", "..."]
}
```

Parser handling is intentionally forgiving about envelopes (plain JSON, fenced
JSON, Claude Code `{"result": "<json>"}`), but validation is strict about the
diagnosis itself:

- required fields must be present and typed;
- severity is normalized (`warn`/`error` accepted, stored as
  `warning`/`critical`);
- confidence is clamped to `[0, 1]`;
- evidence and next checks are capped;
- `needs_human` is always stored as `true`, regardless of model output;
- action types outside the allowed list are dropped and disclosed in
  `filtered_actions`;
- `PAUSE`, `CANCEL`, `KILL`, and any unknown type are never recommended;
- trial/task ids must belong to the run, duplicates are dropped, and
  `QUARANTINE_TASK` requires a task id;
- a response with no evidence, invalid schema, or confidence `< 0.5` is not
  treated as a diagnosis. The deterministic fallback is used instead.

The raw assistant response (redacted and bounded) is kept in the trace artifact
for audit; it is not executed.

## 4. Deterministic fallback

When the assistant is unavailable or its answer is not trustworthy, the
fallback builds a diagnosis from the same context:

- severity from critical/warning Guardian signals, system issues, exclusions,
  and run status;
- likely cause from the primary failure class, Guardian signal, or system issue
  (for example `INFRA_ENV` → environment setup/contamination,
  `VERIFIER_DISAGREEMENT` → verifier repeats disagreed);
- evidence strings cite `run:`, `denominator:`, `failure_class:`,
  `guardian:`, `system_issue:`, `exclusion:`, `action:`, and `event:` records;
- recommended actions map only to the allowed repair set (for example
  `QUARANTINE_TASK` for verifier instability, `REBUILD_ENV` for infrastructure
  failure, `RAISE_TIMEOUT` for budget/timeout, `ESCALATE` when evidence is
  insufficient);
- when there is no deterministic signal, it says so, recommends `ESCALATE`,
  sets `needs_human=true`, and uses low confidence (`0.15`).

The fallback never invents a cause beyond the context and never executes an
action.

## 5. Persistence and audit

- `AssistantIncident` row: request, redacted context, context summary,
  diagnosis, filtered actions, assistant metadata, error, trace hash.
- `AgentRun` (`kind="assistant_incident"`): context/model/fallback steps,
  token/cost usage, trace hash.
- Trace artifact: `assistant/{incident_id}/trace.json`, recorded as a run
  artifact (`kind="assistant_incident"`). It now carries a `budget` snapshot
  and an explicit `redactions` audit list.
- Run event `assistant.incident`: incident id, status, mode, severity,
  confidence, recommended action types, `proposal_only=true`,
  `executed_actions=[]`.
- Approval: the existing run action records the approver in `actor.id`, the
  linked `incident_id`, and `source=incident_approval`.
- Rejection: `assistant.incident.rejected` run event with the reviewer, reason,
  and `executed_actions=[]`.

The trace and incident are read-only audit records. Revising a diagnosis creates
a new incident; it never edits the old one.

## 6. Limitations

- Diagnosis is synchronous. A CLI call can take up to the configured assistant
  budget; clients should use a request timeout of at least several minutes.
- The copilot does not implement an execution endpoint. Approval and execution
  stay on the existing run-action/handoff routes; recommended actions outside
  those routes are advisory only. `approvals`/`rejections` are derived from the
  action log and run events, not stored on the incident.
- The local API has no login. The approver name is self-asserted and recorded
  honestly; a token/OAuth deployment must supply an authenticated principal
  before treating it as an identity.
- The deterministic fallback uses the signals already recorded by Guardian,
  exclusions, and system health. It does not re-run the verifier or probe a
  model.
- The assistant sees bounded verifier/report snippets, not full logs,
  transcripts, gold data, verifier internals, or secrets.
- No task, verifier, gold, score, or measurement object is writable by this
  module.
