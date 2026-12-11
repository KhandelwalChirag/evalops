"""Proposal-only incident copilot for live and completed Benchy runs.

The copilot turns a run (optionally narrowed to a trial or task) into a small,
redacted incident context, asks the *selected* setup assistant for one strict
JSON diagnosis, validates that diagnosis, and stores the result as a durable
``AssistantIncident``. It is deliberately not an executor:

- it never calls the run-action service and never mutates a trial, task,
  verifier, report, score, or measurement;
- it only recommends action types that already exist in ``ActionType``;
- unknown/malformed recommendations are dropped and disclosed;
- an unavailable, invalid, or low-confidence assistant response falls back to a
  deterministic diagnosis derived from Guardian signals, exclusions, and system
  issues instead of inventing a cause.

The assistant adapters, selection rules, and budgets come from
:mod:`benchy.onboarding.assistant` (T4). This module only supplies a new prompt
shape and response parser through ``AssistantRequest``.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from typing import Any, Mapping, Optional

from benchy.domain import AgentRun, AgentStep, AssistantIncident, Run, Trial
from benchy.errors import NotFound, ValidationError
from benchy.hashing import canonical_json, now, sha256_json
from benchy.ids import new_id
from benchy.onboarding.assistant import (
    AssistantLimits,
    AssistantRequest,
    AssistantResponse,
    SetupAssistant,
    redact_secrets,
    redact_url,
    resolve_setup_assistant,
)
from benchy.states import (
    ActionType,
    AgentRunStatus,
    FailureClass,
    RunStatus,
    TrialState,
    Verdict,
)
from benchy.system_health import SystemHealthService

# ---------------------------------------------------------------------------
# Contract constants
# ---------------------------------------------------------------------------

ALLOWED_REPAIR_ACTIONS = frozenset(
    {
        ActionType.RESTART_TRIAL.value,
        ActionType.REQUEUE.value,
        ActionType.REBUILD_ENV.value,
        ActionType.QUARANTINE_TASK.value,
        ActionType.RAISE_TIMEOUT.value,
        ActionType.ESCALATE.value,
        ActionType.PROPOSE_RECIPE_PATCH.value,
    }
)
ACTION_ALIASES = {"RETRY_TRIAL": "RESTART_TRIAL"}
SEVERITIES = frozenset({"critical", "warning", "info"})
MIN_ASSISTANT_CONFIDENCE = 0.5

MAX_CONTEXT_CHARS = 80_000
MAX_EVENT_SCAN = 200
MAX_EVENTS = 30
MAX_EVENT_DATA_KEYS = 12
MAX_STRING_CHARS = 1_200
MAX_REASON_CHARS = 800
MAX_EVIDENCE_ITEMS = 12
MAX_ACTIONS = 8
MAX_NEXT_CHECKS = 10
MAX_TRIAL_DETAILS = 15
MAX_EXCLUSIONS = 20
MAX_GUARDIAN_SIGNALS = 20
MAX_GUARDIAN_ACTIONS = 20
MAX_VERIFIER_TRIALS = 3
MAX_VERIFIER_REPEATS = 2
MAX_VERIFIER_OUTPUT_CHARS = 1_500
MAX_REPORT_EXCERPT_CHARS = 4_000
MAX_ISSUES = 15

_SENSITIVE_EVENT_KINDS = frozenset(
    {
        "sandbox.log",
        "agent.log",
        "model.request",
        "model.response",
        "transcript",
        "verifier.output",
    }
)

_SECRET_KEY_RE = re.compile(
    r"(API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE[_-]?KEY|"
    r"ANTHROPIC|OPENAI|OPENROUTER|NVIDIA|AWS|AZURE|GOOGLE)",
    re.IGNORECASE,
)

INCIDENT_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "summary",
        "severity",
        "likely_cause",
        "evidence",
        "recommended_actions",
        "needs_human",
        "confidence",
        "next_checks",
    ],
    "properties": {
        "summary": {"type": "string", "maxLength": 1_200},
        "severity": {"type": "string", "enum": ["critical", "warning", "info"]},
        "likely_cause": {"type": "string", "maxLength": 2_000},
        "evidence": {
            "type": "array",
            "maxItems": MAX_EVIDENCE_ITEMS,
            "items": {"type": "string", "maxLength": 500},
        },
        "recommended_actions": {
            "type": "array",
            "maxItems": MAX_ACTIONS,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["type", "reason", "confidence"],
                "properties": {
                    "type": {"type": "string", "enum": sorted(ALLOWED_REPAIR_ACTIONS)},
                    "reason": {"type": "string", "maxLength": MAX_REASON_CHARS},
                    "confidence": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                    },
                    "trial_id": {"type": ["string", "null"]},
                    "task_id": {"type": ["string", "null"]},
                },
            },
        },
        "needs_human": {"type": "boolean"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "next_checks": {
            "type": "array",
            "maxItems": MAX_NEXT_CHECKS,
            "items": {"type": "string", "maxLength": 500},
        },
    },
}

SYSTEM_PROMPT = (
    "You are Benchy's incident copilot. Diagnose one benchmark run from the "
    "bounded incident context supplied by the user. You are advisory only: you "
    "cannot execute repairs, edit tasks, edit verifiers, change scores, or read "
    "raw logs/transcripts/secrets beyond the excerpts provided. Recommend only "
    "the allowed repair action types. Cite concrete evidence from the context in "
    "the evidence list. If the context does not support a cause, say so, use a "
    "low confidence, and set needs_human=true. Return exactly one JSON object "
    "matching the supplied schema; no markdown or prose outside the JSON."
)

_FAILURE_CAUSE = {
    FailureClass.MODEL_FAIL.value: "a reproducible model failure",
    FailureClass.TASK_FLAKY.value: "task-level flakiness",
    FailureClass.VERIFIER_UNSTABLE.value: "verifier repeat instability",
    FailureClass.INFRA_ENV.value: "environment setup or contamination",
    FailureClass.INFRA_SANDBOX.value: "sandbox or controller infrastructure",
    FailureClass.INFRA_MODEL.value: "model endpoint or provider infrastructure",
    FailureClass.HARNESS_CRASH.value: "a harness process crash",
    FailureClass.HARNESS_TREE_MUTATED.value: (
        "a harness tree that moved during the trial (the measurement is void)"
    ),
    FailureClass.BUDGET_EXHAUSTED.value: "an exhausted budget or timeout",
    FailureClass.SETUP_BUDGET.value: (
        "a ceiling below the harness's own workflow (setup defect, not a model failure)"
    ),
    FailureClass.POLICY_BLOCKED.value: "a policy block",
    FailureClass.CHECKPOINT_FAILED.value: "a checkpoint validation/restore failure",
    FailureClass.LEASE_LOST.value: "a lost worker lease",
    FailureClass.NODE_LOST.value: "a lost execution node",
    FailureClass.UNSUPPORTED.value: "an unsupported task or harness",
}

_FAILURE_ACTIONS = {
    FailureClass.MODEL_FAIL.value: ["PROPOSE_RECIPE_PATCH", "ESCALATE"],
    FailureClass.TASK_FLAKY.value: ["QUARANTINE_TASK", "ESCALATE"],
    FailureClass.VERIFIER_UNSTABLE.value: ["QUARANTINE_TASK", "ESCALATE"],
    FailureClass.INFRA_ENV.value: ["REBUILD_ENV", "RESTART_TRIAL"],
    FailureClass.INFRA_SANDBOX.value: ["REBUILD_ENV", "REQUEUE"],
    FailureClass.INFRA_MODEL.value: ["RESTART_TRIAL", "ESCALATE"],
    FailureClass.HARNESS_CRASH.value: ["RESTART_TRIAL", "ESCALATE"],
    FailureClass.HARNESS_TREE_MUTATED.value: ["ESCALATE"],
    FailureClass.BUDGET_EXHAUSTED.value: ["RAISE_TIMEOUT", "ESCALATE"],
    FailureClass.SETUP_BUDGET.value: ["RAISE_TIMEOUT", "ESCALATE"],
    FailureClass.POLICY_BLOCKED.value: ["ESCALATE"],
    FailureClass.CHECKPOINT_FAILED.value: ["REBUILD_ENV", "REQUEUE"],
    FailureClass.LEASE_LOST.value: ["REQUEUE"],
    FailureClass.NODE_LOST.value: ["REQUEUE"],
    FailureClass.UNSUPPORTED.value: ["ESCALATE"],
}

_SIGNAL_CAUSE = {
    "TASK_ALL_FAIL": "all scored trials for a task failed",
    "TASK_ALL_PASS": "all scored trials for a task passed",
    "VERIFIER_DISAGREEMENT": "verifier repeats disagreed on identical artifacts",
    "MISSING_EVIDENCE": "terminal trials are missing evidence references",
    "UNKNOWN_PRICE": "some model calls have unknown pricing",
    "RETRY_RATE_SPIKE": "the retry rate is unusually high",
    "LATENCY_DRIFT": "trial latency is more than double the plan or median",
    "TOKENS_PER_TRIAL_DRIFT": "token use is more than double the median trial",
    "COST_DOUBLING": "cost is more than double the plan or median trial",
    "EXCLUSIONS_DISCLOSED": "trials were excluded and disclosed",
    "WORKER_DOWN": "the worker is not running",
    "DOCKER_DOWN": "the Docker daemon is unreachable",
    "CAPACITY_EXHAUSTED": "no local concurrency is available",
    "BROKEN_TASK": "a benchmark task failed its health gate",
    "PREFLIGHT_EXCLUDED_TASK": "a task was excluded during planning",
    "EXCLUDED_TRIAL": "a trial was excluded with a recorded reason",
    "EXCLUSION_WITHOUT_REASON": "a trial was excluded without a recorded reason",
    "ESCALATION": "a Guardian escalation is waiting for human review",
    "PROPOSAL_REVIEW": "a recipe patch proposal is waiting for human review",
    "TASK_QUARANTINED": "a task is quarantined",
    "ACTION_FAILED": "a Guardian repair action failed",
}

_SIGNAL_ACTIONS = {
    "TASK_ALL_FAIL": ["PROPOSE_RECIPE_PATCH", "ESCALATE"],
    "VERIFIER_DISAGREEMENT": ["QUARANTINE_TASK", "ESCALATE"],
    "MISSING_EVIDENCE": ["ESCALATE"],
    "UNKNOWN_PRICE": ["ESCALATE"],
    "RETRY_RATE_SPIKE": ["REQUEUE", "ESCALATE"],
    "LATENCY_DRIFT": ["RAISE_TIMEOUT", "ESCALATE"],
    "TOKENS_PER_TRIAL_DRIFT": ["ESCALATE"],
    "COST_DOUBLING": ["ESCALATE", "PROPOSE_RECIPE_PATCH"],
    "WORKER_DOWN": ["ESCALATE"],
    "DOCKER_DOWN": ["ESCALATE"],
    "CAPACITY_EXHAUSTED": ["ESCALATE"],
    "BROKEN_TASK": ["QUARANTINE_TASK", "ESCALATE"],
    "PREFLIGHT_EXCLUDED_TASK": ["ESCALATE"],
    "EXCLUDED_TRIAL": ["ESCALATE"],
    "EXCLUSION_WITHOUT_REASON": ["ESCALATE"],
    "ESCALATION": ["ESCALATE"],
    "PROPOSAL_REVIEW": ["PROPOSE_RECIPE_PATCH"],
    "TASK_QUARANTINED": ["ESCALATE"],
    "ACTION_FAILED": ["ESCALATE"],
}


class IncidentDiagnosisError(ValueError):
    """The assistant returned a JSON object that is not a valid diagnosis."""


# ---------------------------------------------------------------------------
# Redaction / bounding helpers
# ---------------------------------------------------------------------------


def redact_incident_value(
    value: Any,
    *,
    depth: int = 0,
    max_string: int = MAX_STRING_CHARS,
    max_items: int = 40,
) -> Any:
    """Recursively redact credentials and bound strings/lists/objects."""
    if depth > 6:
        return "<truncated>"
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                result["_truncated"] = f"{len(value) - max_items} field(s) omitted"
                break
            name = str(key)
            if _SECRET_KEY_RE.search(name):
                result[name] = "<redacted>"
            else:
                result[name] = redact_incident_value(
                    item,
                    depth=depth + 1,
                    max_string=max_string,
                    max_items=max_items,
                )
        return result
    if isinstance(value, (list, tuple)):
        items = [
            redact_incident_value(
                item,
                depth=depth + 1,
                max_string=max_string,
                max_items=max_items,
            )
            for item in list(value)[:max_items]
        ]
        if len(value) > max_items:
            items.append(f"<{len(value) - max_items} item(s) omitted>")
        return items
    if isinstance(value, str):
        return redact_secrets(redact_url(value))[:max_string]
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact_secrets(str(value))[:max_string]


def _text(value: Any, limit: int = MAX_STRING_CHARS) -> str:
    if value is None:
        return ""
    return redact_secrets(str(value)).strip()[:limit]


def _float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, value))


def _severity(value: Any) -> str:
    text = str(value or "").strip().lower()
    if text in {"critical", "fatal", "error"}:
        return "critical"
    if text in {"warn", "warning"}:
        return "warning"
    return "info"


# ---------------------------------------------------------------------------
# Response parsing / validation
# ---------------------------------------------------------------------------


def _json_candidates(text: str) -> list[Any]:
    candidates: list[Any] = []
    for block in re.findall(
        r"```(?:json)?\s*(.*?)```", text or "", flags=re.DOTALL | re.IGNORECASE
    ):
        try:
            candidates.append(json.loads(block.strip()))
        except json.JSONDecodeError:
            continue
    stripped = (text or "").strip()
    if stripped:
        try:
            candidates.append(json.loads(stripped))
        except json.JSONDecodeError:
            pass
    decoder = json.JSONDecoder()
    for index, char in enumerate(text or ""):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode((text or "")[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            candidates.append(candidate)
        if len(candidates) > 80:
            break
    return candidates


def _unwrap_incident_payload(value: Any, depth: int = 0) -> Optional[dict[str, Any]]:
    if depth > 5 or not isinstance(value, dict):
        return None
    if "summary" in value and (
        "recommended_actions" in value or "likely_cause" in value
    ):
        return value
    for key in ("diagnosis", "result", "content", "text", "message", "output", "response"):
        nested = value.get(key)
        if isinstance(nested, str):
            parsed = parse_incident_payload(nested)
            if parsed is not None:
                return parsed
        elif isinstance(nested, dict):
            parsed = _unwrap_incident_payload(nested, depth + 1)
            if parsed is not None:
                return parsed
    return None


def parse_incident_payload(text: str) -> Optional[dict[str, Any]]:
    """Extract an incident-shaped JSON object from assistant/CLI output."""
    if not text or not text.strip():
        return None
    for candidate in _json_candidates(text):
        unwrapped = _unwrap_incident_payload(candidate)
        if unwrapped is not None:
            return unwrapped
    return None


def normalize_incident_diagnosis(
    payload: Mapping[str, Any],
    *,
    run: Run,
    trials: list[Trial],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Validate and normalize a parsed diagnosis.

    Returns ``(diagnosis, filtered_actions)``. Unknown action types, invalid
    ids, duplicate actions, and malformed action objects are dropped and
    disclosed rather than executed or silently trusted.
    """
    if not isinstance(payload, Mapping):
        raise IncidentDiagnosisError("assistant diagnosis must be a JSON object")

    summary = _text(payload.get("summary"), 1_200)
    if not summary:
        raise IncidentDiagnosisError("summary is required and must be non-empty")
    likely_cause = _text(payload.get("likely_cause"), 2_000)
    if not likely_cause:
        raise IncidentDiagnosisError("likely_cause is required and must be non-empty")

    severity = _severity(payload.get("severity"))
    if str(payload.get("severity") or "").strip().lower() not in SEVERITIES | {
        "warn",
        "error",
        "fatal",
    }:
        raise IncidentDiagnosisError("severity must be critical, warning, or info")

    confidence_raw = payload.get("confidence")
    if isinstance(confidence_raw, bool) or not isinstance(confidence_raw, (int, float)):
        raise IncidentDiagnosisError("confidence must be a number between 0 and 1")
    confidence = _clamp(float(confidence_raw))

    evidence_raw = payload.get("evidence")
    if evidence_raw is None:
        raise IncidentDiagnosisError("evidence must be a list")
    if isinstance(evidence_raw, str):
        evidence_raw = [evidence_raw]
    if not isinstance(evidence_raw, (list, tuple)):
        raise IncidentDiagnosisError("evidence must be a list")
    evidence = [
        item
        for item in (_text(entry, 500) for entry in list(evidence_raw)[:MAX_EVIDENCE_ITEMS])
        if item
    ]

    next_raw = payload.get("next_checks")
    if next_raw is None:
        next_raw = []
    if isinstance(next_raw, str):
        next_raw = [next_raw]
    if not isinstance(next_raw, (list, tuple)):
        raise IncidentDiagnosisError("next_checks must be a list")
    next_checks = [
        item
        for item in (_text(entry, 500) for entry in list(next_raw)[:MAX_NEXT_CHECKS])
        if item
    ]

    actions_raw = payload.get("recommended_actions")
    if actions_raw is None:
        raise IncidentDiagnosisError("recommended_actions must be a list")
    if not isinstance(actions_raw, (list, tuple)):
        raise IncidentDiagnosisError("recommended_actions must be a list")

    trial_ids = {trial.trial_id for trial in trials}
    task_ids = set(run.spec.task_ids) | {trial.task_id for trial in trials}
    actions: list[dict[str, Any]] = []
    filtered: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for entry in list(actions_raw)[:MAX_ACTIONS]:
        if not isinstance(entry, Mapping):
            filtered.append({"type": "", "reason": "action entry was not an object"})
            continue
        action_type = str(entry.get("type") or "").strip().upper()
        action_type = ACTION_ALIASES.get(action_type, action_type)
        if action_type not in ALLOWED_REPAIR_ACTIONS:
            filtered.append(
                {
                    "type": action_type,
                    "reason": "action type is not an allowed repair action",
                }
            )
            continue
        trial_id = str(entry.get("trial_id") or "").strip()
        task_id = str(entry.get("task_id") or "").strip()
        if trial_id and trial_id not in trial_ids:
            filtered.append(
                {
                    "type": action_type,
                    "trial_id": trial_id,
                    "reason": "trial_id does not belong to this run",
                }
            )
            continue
        if task_id and task_id not in task_ids:
            filtered.append(
                {
                    "type": action_type,
                    "task_id": task_id,
                    "reason": "task_id does not belong to this run",
                }
            )
            continue
        if action_type == ActionType.QUARANTINE_TASK.value and not task_id:
            filtered.append(
                {
                    "type": action_type,
                    "reason": "QUARANTINE_TASK requires a task_id",
                }
            )
            continue
        key = (action_type, trial_id, task_id)
        if key in seen:
            filtered.append(
                {
                    "type": action_type,
                    "trial_id": trial_id,
                    "task_id": task_id,
                    "reason": "duplicate recommendation dropped",
                }
            )
            continue
        seen.add(key)
        reason = _text(entry.get("reason"), MAX_REASON_CHARS)
        if not reason:
            filtered.append(
                {
                    "type": action_type,
                    "reason": "action reason was empty",
                }
            )
            continue
        action_confidence = _clamp(_float(entry.get("confidence"), confidence))
        action = {
            "type": action_type,
            "reason": reason,
            "confidence": round(action_confidence, 4),
        }
        if trial_id:
            action["trial_id"] = trial_id
        if task_id:
            action["task_id"] = task_id
        actions.append(action)

    diagnosis = {
        "summary": summary,
        "severity": severity,
        "likely_cause": likely_cause,
        "evidence": evidence,
        "recommended_actions": actions,
        # The copilot is proposal-only by construction. Even if a model asks
        # for autonomy, this field stays true.
        "needs_human": True,
        "confidence": round(confidence, 4),
        "next_checks": next_checks,
    }
    return diagnosis, filtered


# ---------------------------------------------------------------------------
# Deterministic fallback
# ---------------------------------------------------------------------------


def deterministic_diagnosis(context: Mapping[str, Any], *, reason: str = "") -> dict[str, Any]:
    """Build a grounded diagnosis from the bounded context only.

    This never invents an assistant-style explanation. Every statement maps to
    a count, signal, issue, exclusion, action, or event already present in the
    context. When there is nothing deterministic to report, it says so and asks
    for a human.
    """
    run = dict(context.get("run") or {})
    denominator = dict(context.get("denominator") or {})
    failure_classes = dict(context.get("failure_classes") or {})
    signals = list((context.get("guardian") or {}).get("signals") or [])
    issues = list((context.get("system_health") or {}).get("issues") or [])
    exclusions = list(context.get("exclusions") or [])
    actions = list(context.get("guardian", {}).get("actions") or [])
    run_status = str(run.get("status") or "")
    run_active = run_status in {
        RunStatus.QUEUED.value,
        RunStatus.RUNNING.value,
        RunStatus.PAUSED.value,
    }
    run_scoped_issues = [
        issue for issue in issues if issue.get("run_id") == run.get("run_id")
    ]
    # Global worker/docker/capacity issues are only causal evidence while the
    # run is still active; a completed run's past failure is not caused by a
    # worker that is down today.
    cause_issues = run_scoped_issues or (issues if run_active else [])

    severity = "info"
    if any(str(item.get("level")) == "critical" for item in signals):
        severity = "critical"
    if any(str(item.get("severity")) == "critical" for item in cause_issues):
        severity = "critical"
    if severity == "info" and (
        failure_classes
        or any(str(item.get("level")) in {"warn", "warning"} for item in signals)
        or any(str(item.get("severity")) == "warning" for item in cause_issues)
        or exclusions
    ):
        severity = "warning"
    if severity == "info" and run_status in {
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    }:
        severity = "warning"

    evidence: list[str] = []
    evidence.append(
        f"run:{run.get('run_id', '')} status={run.get('status', '')}"
    )
    evidence.append(
        "denominator: "
        f"{int(denominator.get('terminal') or 0)} terminal / "
        f"{int(denominator.get('trials') or 0)} trials; "
        f"{int(denominator.get('scored') or 0)} scored, "
        f"{int(denominator.get('excluded') or 0)} excluded"
    )
    for failure_class, count in sorted(
        failure_classes.items(), key=lambda item: (-int(item[1]), str(item[0]))
    )[:5]:
        evidence.append(f"failure_class:{failure_class} count={int(count)}")
    for signal in signals[:6]:
        evidence.append(
            f"guardian:{signal.get('code', '')} "
            f"({signal.get('level', '')}): {_text(signal.get('detail'), 300)}"
        )
    for issue in cause_issues[:6]:
        evidence.append(
            f"system_issue:{issue.get('code', '')} "
            f"({issue.get('severity', '')}): {_text(issue.get('title'), 200)}"
        )
    for exclusion in exclusions[:4]:
        evidence.append(
            f"exclusion:{exclusion.get('trial_id', '')} "
            f"class={exclusion.get('failure_class', '')} "
            f"reason={_text(exclusion.get('reason'), 240)}"
        )
    for action in actions[-4:]:
        evidence.append(
            f"action:{action.get('type', '')} status={action.get('status', '')}: "
            f"{_text(action.get('reason'), 240)}"
        )
    recent = list(context.get("recent_events") or [])[-3:]
    for event in recent:
        evidence.append(
            f"event:{event.get('seq', '')} {event.get('kind', '')}"
        )

    primary_failure = ""
    if failure_classes:
        primary_failure = sorted(
            failure_classes.items(), key=lambda item: (-int(item[1]), str(item[0]))
        )[0][0]
    primary_signal = ""
    for level in ("critical", "warn", "warning"):
        for signal in signals:
            if str(signal.get("level")) == level and signal.get("code"):
                primary_signal = str(signal["code"])
                break
        if primary_signal:
            break
    primary_issue = ""
    for issue in cause_issues:
        if issue.get("code"):
            primary_issue = str(issue["code"])
            break

    cause_parts: list[str] = []
    if primary_failure:
        cause_parts.append(
            f"{_FAILURE_CAUSE.get(primary_failure, primary_failure)} "
            f"({primary_failure} on {int(failure_classes.get(primary_failure) or 0)} trial(s))"
        )
    if primary_signal:
        cause_parts.append(
            f"Guardian signal {primary_signal}: "
            f"{_SIGNAL_CAUSE.get(primary_signal, primary_signal)}"
        )
    if primary_issue:
        cause_parts.append(
            f"system issue {primary_issue}: "
            f"{_SIGNAL_CAUSE.get(primary_issue, primary_issue)}"
        )
    if cause_parts:
        likely_cause = "Deterministic evidence points to " + "; ".join(cause_parts) + "."
    else:
        likely_cause = (
            "No deterministic failure signal is present in the bounded context; "
            "there is not enough evidence to name a cause."
        )

    recommended: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    def add(action_type: str, reason: str, *, trial_id: str = "", task_id: str = "") -> None:
        if action_type not in ALLOWED_REPAIR_ACTIONS:
            return
        if action_type == ActionType.QUARANTINE_TASK.value and not task_id:
            return
        key = (action_type, trial_id, task_id)
        if key in seen or len(recommended) >= MAX_ACTIONS:
            return
        seen.add(key)
        item: dict[str, Any] = {
            "type": action_type,
            "reason": _text(reason, MAX_REASON_CHARS),
            "confidence": 0.4,
        }
        if trial_id:
            item["trial_id"] = trial_id
        if task_id:
            item["task_id"] = task_id
        recommended.append(item)

    first_exclusion = exclusions[0] if exclusions else {}
    exclusion_trial = str(first_exclusion.get("trial_id") or "")
    exclusion_task = str(first_exclusion.get("task_id") or "")
    for action_type in _FAILURE_ACTIONS.get(primary_failure, []):
        add(
            action_type,
            f"deterministic failure class {primary_failure}",
            trial_id=exclusion_trial,
            task_id=exclusion_task,
        )
    for signal in signals:
        code = str(signal.get("code") or "")
        for action_type in _SIGNAL_ACTIONS.get(code, []):
            add(
                action_type,
                f"Guardian signal {code}",
                trial_id=str(signal.get("trial_id") or exclusion_trial),
                task_id=str(signal.get("task_id") or exclusion_task),
            )
    for issue in cause_issues:
        code = str(issue.get("code") or "")
        for action_type in _SIGNAL_ACTIONS.get(code, []):
            add(
                action_type,
                f"system issue {code}",
                trial_id=str(issue.get("trial_id") or ""),
                task_id=str(issue.get("task_id") or ""),
            )
    if not recommended and (
        failure_classes or signals or cause_issues or exclusions
    ):
        add("ESCALATE", "deterministic signals need operator review")
    if not recommended:
        add("ESCALATE", "insufficient deterministic evidence; human review required")

    next_checks: list[str] = []
    selected_trial = context.get("selected_trial") or {}
    if selected_trial:
        next_checks.append(
            f"review trial {selected_trial.get('trial_id', '')} verification repeats "
            "and exclusion reason"
        )
    if signals:
        next_checks.append(
            "review Guardian signals: "
            + ", ".join(sorted({str(item.get("code") or "") for item in signals})[:8])
        )
    if cause_issues:
        next_checks.append(
            "review system issues: "
            + ", ".join(
                sorted({str(item.get("code") or "") for item in cause_issues})[:8]
            )
        )
    next_checks.append(
        "if the failure is reproducible, compare a fresh trial with the same "
        "task/model and inspect the environment digest"
    )
    next_checks.append(
        "approve any repair through the existing run actions API; this incident "
        "does not execute actions"
    )

    summary = (
        f"Run {run.get('run_id', '')} is {run.get('status', '')} with "
        f"{int(denominator.get('terminal') or 0)} terminal trial(s) out of "
        f"{int(denominator.get('trials') or 0)}."
    )
    if reason:
        summary += f" Assistant unavailable/invalid: {reason}"
    summary += " This is the deterministic fallback; no action was executed."

    return {
        "summary": _text(summary, 1_200),
        "severity": severity,
        "likely_cause": _text(likely_cause, 2_000),
        "evidence": [item for item in evidence if item][:MAX_EVIDENCE_ITEMS],
        "recommended_actions": recommended,
        "needs_human": True,
        "confidence": 0.35 if (failure_classes or signals or issues or exclusions) else 0.15,
        "next_checks": next_checks[:MAX_NEXT_CHECKS],
    }


# ---------------------------------------------------------------------------
# Trace audit view
# ---------------------------------------------------------------------------

_OMITTED_ITEMS_RE = re.compile(r"^<\d+ item\(s\) omitted>$")
_REDACTED_SENTINEL = "<redacted>"


def redaction_summary(
    value: Any,
    *,
    path: str = "trace",
    out: Optional[list[dict[str, str]]] = None,
    limit: int = 200,
    depth: int = 0,
) -> list[dict[str, str]]:
    """List every path where a value was redacted, truncated, or omitted.

    The incident trace stores already-redacted data. This function does not
    re-redact; it only makes the existing scrubbing auditable so the trace
    viewer can state *what* was withheld instead of silently showing less.
    """
    entries = out if out is not None else []
    if len(entries) >= limit or depth > 14:
        return entries
    if isinstance(value, Mapping):
        if value.get("omitted") and len(value) == 1:
            entries.append(
                {"path": path, "kind": "sensitive_event", "detail": _text(value.get("omitted"), 200)}
            )
            return entries
        for key, item in value.items():
            entries.extend(
                redaction_summary(
                    item,
                    path=f"{path}.{key}",
                    out=entries,
                    limit=limit,
                    depth=depth + 1,
                )
            )
            if len(entries) >= limit:
                break
        return entries
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            entries.extend(
                redaction_summary(
                    item,
                    path=f"{path}[{index}]",
                    out=entries,
                    limit=limit,
                    depth=depth + 1,
                )
            )
            if len(entries) >= limit:
                break
        return entries
    if isinstance(value, str):
        if value == _REDACTED_SENTINEL or _REDACTED_SENTINEL in value:
            entries.append({"path": path, "kind": "secret", "detail": "credential redacted"})
        elif value == "<truncated>" or _OMITTED_ITEMS_RE.match(value):
            entries.append({"path": path, "kind": "truncated", "detail": _text(value, 120)})
    return entries


def _prompt_sha(prompt: str) -> str:
    return hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()


def incident_trace_view(
    incident: AssistantIncident,
    trace: Mapping[str, Any],
    *,
    steps: Optional[list[Mapping[str, Any]]] = None,
) -> dict[str, Any]:
    """Build the read-only trace view rendered by the incident trace viewer.

    Everything here is already redacted and bounded by the trace writer. The
    view exposes prompt, steps (tool calls/decisions), budgets, response, and
    the explicit redaction list. It never exposes a way to execute an action.
    """
    prompt = str(trace.get("prompt") or "")
    assistant = dict(trace.get("assistant") or {})
    limits = dict(assistant.get("limits") or {})
    response = dict(trace.get("response") or {})
    step_items = [dict(item) for item in (steps or [])]
    return {
        "incident_id": incident.incident_id,
        "run_id": incident.run_id,
        "trial_id": incident.trial_id or "",
        "task_id": incident.task_id or "",
        "agent_run_id": incident.agent_run_id,
        "trace_sha": incident.trace_sha,
        "schema_version": trace.get("schema_version", 1),
        "proposal_only": True,
        "executed_actions": [],
        "generated_at": (trace.get("context") or {}).get("generated_at"),
        "prompt": {
            "sha256": _prompt_sha(prompt),
            "chars": len(prompt),
            "text": prompt,
        },
        "steps": step_items,
        "tool_calls": [
            item
            for item in step_items
            if str(item.get("kind") or "") in {"tool", "model", "decision"}
        ],
        "budgets": {
            "limits": limits,
            "prompt_chars": len(prompt),
            "context_chars": len(canonical_json(trace.get("context") or {})),
            "prompt_tokens": int(response.get("prompt_tokens") or 0),
            "completion_tokens": int(response.get("completion_tokens") or 0),
            "cost_usd": round(float(response.get("cost_usd") or 0.0), 6),
            "assistant_status": str(assistant.get("status") or "not_called"),
            "fallback": incident.mode != "assistant",
        },
        "context": dict(trace.get("context") or {}),
        "response": response,
        "diagnosis": dict(trace.get("diagnosis") or {}),
        "filtered_actions": [dict(item) for item in trace.get("filtered_actions") or []],
        "fallback_reason": str(trace.get("fallback_reason") or ""),
        "redactions": [dict(item) for item in trace.get("redactions") or []],
    }


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


class AssistantIncidentService:
    """Build context, call the selected assistant once, and persist a proposal."""

    def __init__(
        self,
        context: Any,
        *,
        assistant: Optional[SetupAssistant] = None,
        assistant_options: Optional[Mapping[str, Any]] = None,
        limits: Optional[AssistantLimits] = None,
        health_service: Optional[SystemHealthService] = None,
    ):
        self.context = context
        self.store = context.store
        self.settings = context.settings
        self.assistant = assistant
        self.assistant_options = dict(assistant_options or {})
        self.limits = limits
        self.health_service = health_service

    # -- public API -------------------------------------------------------

    def diagnose(
        self,
        *,
        run_id: str,
        trial_id: str = "",
        task_id: str = "",
        assistant_harness: str = "",
        model: str = "",
        base_url: str = "",
        focus: str = "",
        assistant: Optional[SetupAssistant] = None,
        assistant_options: Optional[Mapping[str, Any]] = None,
    ) -> AssistantIncident:
        run = self.store.get_run(run_id)
        trials = self.store.list_trials(run_id, limit=1000)
        trial = self._select_trial(run, trials, trial_id, task_id)
        selected_task = self._select_task(run, trials, trial, task_id)
        focus_text = _text(focus, 1_000)
        context = self.build_context(
            run,
            trial=trial,
            task_id=selected_task,
            focus=focus_text,
            trials=trials,
        )
        request_payload = {
            "run_id": run.run_id,
            "trial_id": trial.trial_id if trial else "",
            "task_id": selected_task or "",
            "assistant_harness": assistant_harness,
            "model": model,
            "base_url": redact_url(base_url) if base_url else "",
            "focus": focus_text,
        }

        options = dict(self.assistant_options)
        options.update(dict(assistant_options or {}))
        if model:
            options["model"] = model
        if base_url:
            options["base_url"] = base_url
        if self.limits is not None:
            options.setdefault("timeout_s", self.limits.timeout_s)
            options.setdefault("max_wall_clock_s", self.limits.max_wall_clock_s)
            options.setdefault("max_output_chars", self.limits.max_output_chars)
            options.setdefault("max_prompt_tokens", self.limits.max_prompt_tokens)
            options.setdefault("max_completion_tokens", self.limits.max_completion_tokens)
        limits_info = AssistantLimits.from_options(options).to_dict()

        if assistant is not None:
            selection: Any = assistant
        elif assistant_harness:
            selection = assistant_harness
        elif self.assistant is not None:
            selection = self.assistant
        else:
            selection = None
        try:
            setup_assistant, assistant_info = resolve_setup_assistant(
                selection,
                settings=self.settings,
                store=self.store,
                project_id=run.project_id,
                options=options,
            )
        except Exception as exc:  # noqa: BLE001 - selection failure must fall back
            setup_assistant = None
            assistant_info = {
                "kind": str(selection or "deterministic"),
                "selected": str(selection or "deterministic"),
                "label": "deterministic-scanner",
                "model": "",
                "available": False,
                "reason": redact_secrets(
                    f"assistant selection failed: {type(exc).__name__}: {exc}"
                ),
            }

        assistant_info = dict(assistant_info)
        assistant_info.setdefault("limits", limits_info)

        if setup_assistant is None or not assistant_info.get("available", True):
            reason = str(
                assistant_info.get("reason")
                or "no assistant is selected; configure one or choose an installed harness"
            )
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=[],
                error=reason,
                response=None,
                prompt="",
                assistant_diagnosis=None,
            )

        prompt = self._build_prompt(context, focus_text)
        request = AssistantRequest(
            prompt=prompt,
            system=SYSTEM_PROMPT,
            context=context,
            workdir=str(
                self.settings.home
                / "assistant-incidents"
                / new_id("evt")
            ),
            attempt=0,
            schema=INCIDENT_RESPONSE_SCHEMA,
            parser=parse_incident_payload,
            invalid_output_error=(
                "assistant response did not contain an incident diagnosis object"
            ),
        )
        try:
            response = setup_assistant.propose(request)
        except Exception as exc:  # noqa: BLE001 - adapter failures are contained
            reason = redact_secrets(
                f"assistant call failed: {type(exc).__name__}: {exc}"
            )
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=[],
                error=reason,
                response=None,
                prompt=prompt,
                assistant_diagnosis=None,
            )

        if isinstance(response, Mapping):
            # Compatible fakes and lightweight integrations may return the
            # parsed object directly. Normalise it through the same budget /
            # validation path instead of trusting it.
            response = AssistantResponse(
                status="ok",
                text=canonical_json(dict(response)),
                parsed=dict(response),
                prompt_tokens=0,
                completion_tokens=0,
            )

        if not response.ok:
            reason = (
                f"assistant {response.status}: "
                f"{response.error or 'no usable incident diagnosis'}"
            )
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=[],
                error=redact_secrets(reason),
                response=response,
                prompt=prompt,
                assistant_diagnosis=None,
            )

        try:
            diagnosis, filtered = normalize_incident_diagnosis(
                response.parsed, run=run, trials=trials
            )
        except IncidentDiagnosisError as exc:
            reason = f"assistant output failed schema validation: {exc}"
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=[],
                error=reason,
                response=response,
                prompt=prompt,
                assistant_diagnosis=None,
            )

        if not diagnosis["evidence"]:
            reason = "assistant diagnosis cited no evidence"
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=filtered,
                error=reason,
                response=response,
                prompt=prompt,
                assistant_diagnosis=diagnosis,
            )

        if float(diagnosis["confidence"]) < MIN_ASSISTANT_CONFIDENCE:
            reason = (
                f"assistant confidence {diagnosis['confidence']:.2f} is below "
                f"the {MIN_ASSISTANT_CONFIDENCE:.2f} threshold"
            )
            return self._persist(
                run=run,
                trial=trial,
                task_id=selected_task,
                request=request_payload,
                context=context,
                status="FALLBACK",
                mode="deterministic",
                assistant_info=assistant_info,
                diagnosis=deterministic_diagnosis(context, reason=reason),
                filtered_actions=filtered,
                error=reason,
                response=response,
                prompt=prompt,
                assistant_diagnosis=diagnosis,
            )

        return self._persist(
            run=run,
            trial=trial,
            task_id=selected_task,
            request=request_payload,
            context=context,
            status="PROPOSED",
            mode="assistant",
            assistant_info=assistant_info,
            diagnosis=diagnosis,
            filtered_actions=filtered,
            error="",
            response=response,
            prompt=prompt,
            assistant_diagnosis=diagnosis,
        )

    # -- context ----------------------------------------------------------

    def build_context(
        self,
        run: Run,
        *,
        trial: Optional[Trial] = None,
        task_id: str = "",
        focus: str = "",
        trials: Optional[list[Trial]] = None,
    ) -> dict[str, Any]:
        trials = list(trials) if trials is not None else self.store.list_trials(
            run.run_id, limit=1000
        )
        denominator, failure_classes = self._denominator(trials)
        exclusions = [
            {
                "trial_id": item.trial_id,
                "task_id": item.task_id,
                "failure_class": item.failure_class.value,
                "reason": _text(item.exclude_reason, 600),
                "updated_at": item.updated_at,
            }
            for item in trials
            if item.excluded
        ][:MAX_EXCLUSIONS]

        report_excerpt: dict[str, Any] = {}
        try:
            report = self.store.get_report(run.run_id).get("json") or {}
        except Exception:  # noqa: BLE001 - a missing report is not fatal
            report = {}
        if isinstance(report, Mapping) and report:
            fields: dict[str, Any] = {}
            for key in (
                "denominator",
                "cost",
                "integrity",
                "verification",
                "recovery",
            ):
                if key in report:
                    fields[key] = redact_incident_value(
                        report[key], max_string=600, max_items=20
                    )
            report_excerpt = {
                "fields": fields,
                "excerpt": _text(
                    canonical_json(fields), MAX_REPORT_EXCERPT_CHARS
                ),
            }

        system_health = self._system_health_section(run)

        context: dict[str, Any] = {
            "generated_at": now(),
            "focus": focus,
            "run": self._run_section(run),
            "denominator": denominator,
            "failure_classes": failure_classes,
            "exclusions": exclusions,
            "selected_trial": self._trial_section(trial) if trial else None,
            "selected_task": self._task_section(task_id, trials) if task_id else None,
            "guardian": self._guardian_section(run),
            "recent_events": self._events_section(run.run_id),
            "verifier_snippets": self._verifier_snippets(trials, trial),
            "report_excerpt": report_excerpt,
            "recovery_audit": self._recovery_section(run),
            "system_health": system_health,
        }
        context = self._enforce_context_budget(context)
        return context

    def _select_trial(
        self,
        run: Run,
        trials: list[Trial],
        trial_id: str,
        task_id: str,
    ) -> Optional[Trial]:
        if not trial_id:
            return None
        try:
            trial = self.store.get_trial(trial_id)
        except NotFound as exc:
            raise NotFound(f"trial not found: {trial_id}") from exc
        if trial.run_id != run.run_id:
            raise NotFound("trial does not belong to this run")
        if task_id and trial.task_id != task_id:
            raise ValidationError(
                "trial_id and task_id do not refer to the same task",
                fields={"trial_id": trial.trial_id, "task_id": task_id},
            )
        return trial

    def _select_task(
        self,
        run: Run,
        trials: list[Trial],
        trial: Optional[Trial],
        task_id: str,
    ) -> str:
        value = task_id or (trial.task_id if trial else "")
        if not value:
            return ""
        known = set(run.spec.task_ids) | {item.task_id for item in trials}
        if value not in known:
            raise NotFound(f"task not part of this run: {value}")
        return value

    def _denominator(
        self, trials: list[Trial]
    ) -> tuple[dict[str, Any], dict[str, int]]:
        terminal_states = {TrialState.VERDICT, TrialState.DEAD}
        terminal = [item for item in trials if item.state in terminal_states]
        scored = [
            item
            for item in terminal
            if not item.excluded and item.verdict in {Verdict.PASS, Verdict.FAIL}
        ]
        passed = sum(1 for item in scored if item.verdict is Verdict.PASS)
        failed = sum(1 for item in scored if item.verdict is Verdict.FAIL)
        errors = sum(1 for item in scored if item.verdict is Verdict.ERROR)
        by_state = Counter(item.state.value for item in trials)
        failure_classes = Counter(
            item.failure_class.value
            for item in trials
            if item.failure_class is not FailureClass.NONE
        )
        denominator = {
            "trials": len(trials),
            "terminal": len(terminal),
            "scored": len(scored),
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "excluded": sum(1 for item in trials if item.excluded),
            "in_flight": len(trials) - len(terminal),
            "by_state": dict(sorted(by_state.items())),
        }
        return denominator, dict(sorted(failure_classes.items()))

    def _run_section(self, run: Run) -> dict[str, Any]:
        return {
            "run_id": run.run_id,
            "project_id": run.project_id,
            "status": run.status.value,
            "created_at": run.created_at,
            "started_at": run.started_at,
            "finished_at": run.finished_at,
            "harness_manifest_id": run.spec.harness_manifest_id,
            "benchmark_version_ids": sorted(
                {arm.benchmark_version_id for arm in run.spec.arms}
            ),
            "model_ids": run.spec.model_ids(),
            "task_ids": list(run.spec.task_ids)[:100],
            "trials_per_task": run.spec.trials_per_task,
            "verification_repeats": run.spec.verification.repeats,
            "budget": redact_incident_value(run.spec.budget.to_dict(), max_items=20),
            "labels": redact_incident_value(run.labels, max_items=20),
        }

    def _trial_section(self, trial: Trial) -> dict[str, Any]:
        return {
            "trial_id": trial.trial_id,
            "task_id": trial.task_id,
            "model_id": trial.model_id,
            "trial_index": trial.trial_index,
            "benchmark_version_id": trial.benchmark_version_id,
            "state": trial.state.value,
            "verdict": trial.verdict.value if trial.verdict else None,
            "failure_class": trial.failure_class.value,
            "excluded": trial.excluded,
            "exclude_reason": _text(trial.exclude_reason, 800),
            "attempts": trial.attempts,
            "cost_usd": round(float(trial.cost_usd or 0.0), 6),
            "prompt_tokens": int(trial.prompt_tokens or 0),
            "completion_tokens": int(trial.completion_tokens or 0),
            "duration_s": round(float(trial.duration_s or 0.0), 3),
            "env_digest": trial.env_digest,
            "manifest_hash": trial.manifest_hash,
            "evidence_refs": sorted(str(key) for key in (trial.evidence or {})),
            "verification": self._verification_section(trial),
        }

    def _task_section(self, task_id: str, trials: list[Trial]) -> dict[str, Any]:
        items = [item for item in trials if item.task_id == task_id]
        denominator, failure_classes = self._denominator(items)
        return {
            "task_id": task_id,
            "denominator": denominator,
            "failure_classes": failure_classes,
            "trials": [
                self._trial_section(item) for item in items[:MAX_TRIAL_DETAILS]
            ],
        }

    def _verification_section(self, trial: Trial) -> dict[str, Any]:
        verification = dict(trial.verification or {})
        repeats = []
        for repeat in list(verification.get("repeats") or [])[:MAX_VERIFIER_REPEATS]:
            if not isinstance(repeat, Mapping):
                continue
            repeats.append(
                {
                    "repeat": repeat.get("repeat"),
                    "verdict": repeat.get("verdict"),
                    "exit_code": repeat.get("exit_code"),
                    "duration_s": repeat.get("duration_s"),
                    "command": _text(repeat.get("command"), 400),
                    "detail": _text(repeat.get("detail"), 400),
                    "output_tail": _text(
                        str(repeat.get("output") or "")[-MAX_VERIFIER_OUTPUT_CHARS:],
                        MAX_VERIFIER_OUTPUT_CHARS,
                    ),
                }
            )
        return {
            "verdict": verification.get("verdict"),
            "failure_class": verification.get("failure_class"),
            "excluded": verification.get("excluded"),
            "confidence": _text(verification.get("confidence"), 200),
            "agreement": _text(verification.get("agreement"), 200),
            "detail": _text(verification.get("detail"), 600),
            "tampered": [
                _text(item, 300) for item in (verification.get("tampered") or [])[:10]
            ],
            "environment_digest": _text(verification.get("environment_digest"), 200),
            "repeats": repeats,
        }

    def _guardian_section(self, run: Run) -> dict[str, Any]:
        summary_recovery = (run.summary or {}).get("recovery") or {}
        signals = list((run.recovery or {}).get("guardian") or [])
        if not signals:
            signals = list(summary_recovery.get("guardian_signals") or [])
        bounded_signals = [
            {
                "level": _severity(item.get("level")),
                "code": _text(item.get("code"), 120),
                "detail": _text(item.get("detail"), 600),
                "trial_id": _text(item.get("trial_id"), 120),
                "task_id": _text(item.get("task_id"), 160),
            }
            for item in signals[:MAX_GUARDIAN_SIGNALS]
            if isinstance(item, Mapping)
        ]
        proposal = (run.recovery or {}).get("guardian_proposal") or summary_recovery.get(
            "guardian_tier_c", {}
        ).get("proposal")
        proposal_summary: dict[str, Any] = {}
        if isinstance(proposal, Mapping):
            proposal_summary = {
                "proposal_id": _text(proposal.get("proposal_id"), 120),
                "kind": _text(proposal.get("kind"), 120),
                "confidence": _float(proposal.get("confidence")),
                "status": _text(proposal.get("status"), 80),
                "evidence": [
                    _text(item, 300)
                    for item in list(proposal.get("evidence") or [])[:8]
                ],
                "reason": _text(
                    (proposal.get("payload") or {}).get("reason")
                    if isinstance(proposal.get("payload"), Mapping)
                    else "",
                    600,
                ),
                "proposal_only": True,
            }
        actions = []
        try:
            stored_actions = self.store.list_actions(run.run_id)
        except Exception:  # noqa: BLE001
            stored_actions = []
        for action in stored_actions[-MAX_GUARDIAN_ACTIONS:]:
            actions.append(
                {
                    "action_id": action.action_id,
                    "type": action.type.value,
                    "status": action.status.value,
                    "actor": _text((action.actor or {}).get("id"), 120),
                    "trial_id": action.trial_id,
                    "task_id": action.task_id,
                    "reason": _text(action.reason, 600),
                    "evidence_refs": list(action.evidence_refs)[:8],
                }
            )
        return {
            "signals": bounded_signals,
            "actions": actions,
            "proposal": proposal_summary,
        }

    def _events_section(self, run_id: str) -> list[dict[str, Any]]:
        try:
            total = self.store.event_seq(run_id)
            events = self.store.list_events(
                run_id,
                after_seq=max(0, total - MAX_EVENT_SCAN),
                limit=MAX_EVENT_SCAN,
            )
        except Exception:  # noqa: BLE001 - event history is best-effort
            return []
        recent = events[-MAX_EVENTS:]
        result: list[dict[str, Any]] = []
        for event in recent:
            data: dict[str, Any] = {}
            if event.kind not in _SENSITIVE_EVENT_KINDS:
                bounded = redact_incident_value(
                    event.data or {},
                    max_string=500,
                    max_items=MAX_EVENT_DATA_KEYS,
                )
                data = dict(bounded) if isinstance(bounded, Mapping) else {}
            else:
                data = {
                    "omitted": "raw log/transcript content is not included in incident context"
                }
            result.append(
                {
                    "seq": event.seq,
                    "ts": event.ts,
                    "kind": event.kind,
                    "trial_id": event.trial_id,
                    "actor": _text((event.actor or {}).get("id"), 120),
                    "data": data,
                }
            )
        return result

    def _verifier_snippets(
        self, trials: list[Trial], selected: Optional[Trial]
    ) -> list[dict[str, Any]]:
        candidates: list[Trial] = []
        if selected is not None:
            candidates.append(selected)
        for trial in trials:
            if selected is not None and trial.trial_id == selected.trial_id:
                continue
            if trial.excluded or trial.failure_class is not FailureClass.NONE:
                candidates.append(trial)
            if len(candidates) >= MAX_VERIFIER_TRIALS:
                break
        snippets = []
        for trial in candidates[:MAX_VERIFIER_TRIALS]:
            if not trial.verification:
                continue
            snippets.append(
                {
                    "trial_id": trial.trial_id,
                    "task_id": trial.task_id,
                    "verification": self._verification_section(trial),
                }
            )
        return snippets

    def _recovery_section(self, run: Run) -> dict[str, Any]:
        recovery = dict(run.recovery or {})
        keys = (
            "retries",
            "restarts",
            "requeues",
            "quarantines",
            "escalations",
            "pauses",
            "quarantined_tasks",
            "interrupted",
            "timeout_extensions",
            "checkpoint_rejections",
            "preflight_exclusions",
            "runtime",
            "isolated",
            "finalized_at",
            "bundle",
        )
        selected = {key: recovery[key] for key in keys if key in recovery}
        return redact_incident_value(selected, max_string=600, max_items=30)

    def _system_health_section(self, run: Run) -> dict[str, Any]:
        try:
            service = self.health_service or SystemHealthService(
                settings=self.settings,
                store=self.store,
                worker=getattr(self.context, "worker", None),
                groups=getattr(self.context, "groups", None),
                project_id=run.project_id,
            )
            payload = service.issues(run.project_id, limit=100)
            items = list(payload.get("items") or [])
            relevant = [
                item
                for item in items
                if not item.get("run_id") or item.get("run_id") == run.run_id
            ][:MAX_ISSUES]
            return {
                "issues": [
                    {
                        "issue_id": item.get("issue_id"),
                        "kind": item.get("kind"),
                        "severity": _severity(item.get("severity")),
                        "code": item.get("code"),
                        "title": _text(item.get("title"), 300),
                        "detail": _text(item.get("detail"), 600),
                        "run_id": item.get("run_id"),
                        "trial_id": item.get("trial_id"),
                        "task_id": item.get("task_id"),
                        "source": item.get("source"),
                    }
                    for item in relevant
                ],
                "counts": dict(payload.get("counts") or {}),
                "truncated": bool(payload.get("truncated")),
            }
        except Exception as exc:  # noqa: BLE001 - health is an optional signal
            return {
                "issues": [],
                "counts": {},
                "truncated": False,
                "error": redact_secrets(f"{type(exc).__name__}: {exc}")[:600],
            }

    def _enforce_context_budget(self, context: dict[str, Any]) -> dict[str, Any]:
        """Guarantee a hard upper bound on serialized context size."""
        if len(canonical_json(context)) <= MAX_CONTEXT_CHARS:
            return context
        trimmed = dict(context)
        trimmed["report_excerpt"] = {}
        if len(canonical_json(trimmed)) <= MAX_CONTEXT_CHARS:
            return trimmed
        trimmed["verifier_snippets"] = []
        trimmed["recent_events"] = list(trimmed.get("recent_events") or [])[-5:]
        if len(canonical_json(trimmed)) <= MAX_CONTEXT_CHARS:
            return trimmed
        trimmed["exclusions"] = list(trimmed.get("exclusions") or [])[:5]
        guardian = dict(trimmed.get("guardian") or {})
        guardian["signals"] = list(guardian.get("signals") or [])[:5]
        guardian["actions"] = list(guardian.get("actions") or [])[-5:]
        trimmed["guardian"] = guardian
        selected_task = trimmed.get("selected_task")
        if isinstance(selected_task, Mapping):
            task_copy = dict(selected_task)
            task_copy["trials"] = list(task_copy.get("trials") or [])[:5]
            trimmed["selected_task"] = task_copy
        trimmed["system_health"] = {
            key: value
            for key, value in dict(trimmed.get("system_health") or {}).items()
            if key != "issues"
        }
        if len(canonical_json(trimmed)) <= MAX_CONTEXT_CHARS:
            return trimmed
        # Last-resort compact projection. It still states the denominator and
        # health counts, so the fallback remains grounded.
        return {
            "generated_at": context.get("generated_at"),
            "focus": context.get("focus", ""),
            "run": context.get("run") or {},
            "denominator": context.get("denominator") or {},
            "failure_classes": context.get("failure_classes") or {},
            "exclusions": list(context.get("exclusions") or [])[:3],
            "guardian": {
                "signals": list((context.get("guardian") or {}).get("signals") or [])[:3],
                "actions": list((context.get("guardian") or {}).get("actions") or [])[-3:],
            },
            "system_health": {
                "counts": dict((context.get("system_health") or {}).get("counts") or {}),
            },
            "_truncated": True,
        }

    # -- prompt / persistence ---------------------------------------------

    def _build_prompt(self, context: Mapping[str, Any], focus: str) -> str:
        return (
            "Diagnose this Benchy run incident from the bounded context below.\n"
            "Rules:\n"
            "- Return exactly one JSON object matching the schema.\n"
            "- Cite concrete evidence strings from the context.\n"
            "- Recommend only these repair action types: "
            + ", ".join(sorted(ALLOWED_REPAIR_ACTIONS))
            + ".\n"
            "- You cannot execute repairs or edit tasks/verifiers.\n"
            "- If evidence is insufficient, use low confidence and needs_human=true.\n"
            "- Do not invent logs, transcripts, secrets, or measurements.\n\n"
            f"Focus: {focus or 'general failure diagnosis'}\n\n"
            "Response JSON schema:\n"
            + canonical_json(INCIDENT_RESPONSE_SCHEMA)
            + "\n\nIncident context:\n"
            + canonical_json(context)
        )

    def _persist(
        self,
        *,
        run: Run,
        trial: Optional[Trial],
        task_id: str,
        request: dict[str, Any],
        context: dict[str, Any],
        status: str,
        mode: str,
        assistant_info: Mapping[str, Any],
        diagnosis: dict[str, Any],
        filtered_actions: list[dict[str, Any]],
        error: str,
        response: Optional[AssistantResponse],
        prompt: str,
        assistant_diagnosis: Optional[dict[str, Any]],
    ) -> AssistantIncident:
        incident_id = new_id("inc")
        agent_run_id = new_id("agent")
        agent_status = (
            AgentRunStatus.SUCCEEDED
            if diagnosis
            else AgentRunStatus.FAILED
        )
        assistant_payload = dict(assistant_info)
        assistant_payload.update(
            {
                "used": bool(response is not None and response.ok and mode == "assistant"),
                "status": "ok" if response is not None and response.ok else (
                    response.status if response is not None else "unavailable"
                ),
                "error": _text(error, 1_000),
                "duration_s": round(float(response.duration_s), 3) if response else 0.0,
                "prompt_tokens": int(response.prompt_tokens) if response else 0,
                "completion_tokens": int(response.completion_tokens) if response else 0,
                "cost_usd": round(float(response.cost_usd), 6) if response else 0.0,
                "proposal_only": True,
            }
        )

        steps = [
            AgentStep(
                index=0,
                kind="decision",
                name="incident.context",
                input={
                    "run_id": run.run_id,
                    "trial_id": trial.trial_id if trial else "",
                    "task_id": task_id,
                    "focus": request.get("focus", ""),
                },
                output={
                    "trials": int((context.get("denominator") or {}).get("trials") or 0),
                    "events": len(context.get("recent_events") or []),
                    "context_sha": sha256_json(context),
                    "context_chars": len(canonical_json(context)),
                },
            )
        ]
        if response is not None:
            steps.append(
                AgentStep(
                    index=len(steps),
                    kind="model",
                    name=str(assistant_info.get("label") or assistant_info.get("kind") or "assistant"),
                    input={
                        "prompt_sha": sha256_json(prompt),
                        "prompt_chars": len(prompt),
                        "schema": "assistant-incident/v1",
                    },
                    output={
                        "status": response.status,
                        "parsed": bool(response.parsed),
                        "error": _text(response.error, 1_000),
                    },
                    status="ok" if response.ok else "error",
                    duration_s=response.duration_s,
                    prompt_tokens=response.prompt_tokens,
                    completion_tokens=response.completion_tokens,
                    cost_usd=response.cost_usd,
                )
            )
        if mode != "assistant":
            steps.append(
                AgentStep(
                    index=len(steps),
                    kind="decision",
                    name="incident.fallback",
                    input={"reason": _text(error, 1_000)},
                    output={"severity": diagnosis.get("severity")},
                    status="fallback",
                )
            )

        trace = {
            "schema_version": 1,
            "incident_id": incident_id,
            "agent_run_id": agent_run_id,
            "run_id": run.run_id,
            "trial_id": trial.trial_id if trial else "",
            "task_id": task_id,
            "request": request,
            "assistant": assistant_payload,
            "prompt": _text(prompt, 120_000),
            "context": context,
            "response": {
                "status": response.status if response else "not_called",
                "error": _text(response.error, 2_000) if response else "",
                "text": _text(response.text, 40_000) if response else "",
                "trace": redact_incident_value(response.trace, max_string=1_000)
                if response
                else {},
                "prompt_tokens": int(response.prompt_tokens) if response else 0,
                "completion_tokens": int(response.completion_tokens) if response else 0,
                "cost_usd": float(response.cost_usd) if response else 0.0,
            },
            "assistant_diagnosis": assistant_diagnosis,
            "diagnosis": diagnosis,
            "filtered_actions": filtered_actions,
            "fallback_reason": _text(error, 2_000),
            "proposal_only": True,
            "executed_actions": [],
        }
        trace["budget"] = {
            "limits": dict(assistant_payload.get("limits") or {}),
            "context_chars": len(canonical_json(context)),
            "prompt_chars": len(prompt),
            "prompt_tokens": int(response.prompt_tokens) if response else 0,
            "completion_tokens": int(response.completion_tokens) if response else 0,
            "cost_usd": round(float(response.cost_usd), 6) if response else 0.0,
        }
        trace["redactions"] = redaction_summary(trace)
        artifact = self.context.artifacts.put_json(
            trace, f"assistant/{incident_id}/trace.json"
        )
        try:
            self.context.artifacts.record(
                self.store, run.run_id, artifact, kind="assistant_incident"
            )
        except Exception:  # noqa: BLE001 - trace remains content-addressed
            pass

        agent = AgentRun(
            agent_run_id=agent_run_id,
            project_id=run.project_id,
            kind="assistant_incident",
            status=agent_status,
            spec_name="assistant-incident",
            spec_version="1.0.0",
            model=str(
                assistant_info.get("label")
                or assistant_info.get("kind")
                or "deterministic"
            ),
            steps=steps,
            prompt_tokens=int(response.prompt_tokens) if response else 0,
            completion_tokens=int(response.completion_tokens) if response else 0,
            cost_usd=float(response.cost_usd) if response else 0.0,
            trace_sha=artifact.sha256,
            error=_text(error, 2_000),
            finished_at=time.time(),
        )
        self.store.save_agent_run(agent)

        context_summary = {
            "trials": int((context.get("denominator") or {}).get("trials") or 0),
            "terminal": int((context.get("denominator") or {}).get("terminal") or 0),
            "scored": int((context.get("denominator") or {}).get("scored") or 0),
            "excluded": int((context.get("denominator") or {}).get("excluded") or 0),
            "failure_classes": dict(context.get("failure_classes") or {}),
            "guardian_codes": sorted(
                {
                    str(item.get("code") or "")
                    for item in ((context.get("guardian") or {}).get("signals") or [])
                    if item.get("code")
                }
            ),
            "issue_codes": sorted(
                {
                    str(item.get("code") or "")
                    for item in ((context.get("system_health") or {}).get("issues") or [])
                    if item.get("code")
                }
            ),
            "event_kinds": sorted(
                {
                    str(item.get("kind") or "")
                    for item in (context.get("recent_events") or [])
                    if item.get("kind")
                }
            ),
        }
        incident = AssistantIncident(
            incident_id=incident_id,
            project_id=run.project_id,
            run_id=run.run_id,
            trial_id=trial.trial_id if trial else None,
            task_id=task_id or None,
            status=status,
            mode=mode,
            request=request,
            assistant=assistant_payload,
            context=context,
            context_summary=context_summary,
            diagnosis=diagnosis,
            filtered_actions=filtered_actions,
            agent_run_id=agent_run_id,
            trace_sha=artifact.sha256,
            error=_text(error, 2_000),
            executed_actions=[],
        )
        self.store.save_assistant_incident(incident)
        try:
            self.store.append_event(
                run.run_id,
                "assistant.incident",
                {
                    "incident_id": incident_id,
                    "status": status,
                    "mode": mode,
                    "severity": diagnosis.get("severity"),
                    "confidence": diagnosis.get("confidence"),
                    "recommended_actions": [
                        item.get("type")
                        for item in (diagnosis.get("recommended_actions") or [])
                    ],
                    "proposal_only": True,
                    "executed_actions": [],
                },
                actor={"type": "assistant", "id": str(assistant_payload.get("kind") or "deterministic")},
            )
        except Exception:  # noqa: BLE001 - the incident row is already durable
            pass
        return incident


__all__ = [
    "ALLOWED_REPAIR_ACTIONS",
    "AssistantIncidentService",
    "INCIDENT_RESPONSE_SCHEMA",
    "IncidentDiagnosisError",
    "MIN_ASSISTANT_CONFIDENCE",
    "SYSTEM_PROMPT",
    "deterministic_diagnosis",
    "incident_trace_view",
    "normalize_incident_diagnosis",
    "parse_incident_payload",
    "redact_incident_value",
    "redaction_summary",
]
