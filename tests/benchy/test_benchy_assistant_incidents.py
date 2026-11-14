"""T7 assistant incident copilot: proposal-only diagnosis and API.

All assistant calls use a local fake adapter. No network, Docker, or worker is
required; the shared context fixture runs the simulated runtime.
"""

from __future__ import annotations

import json

from benchy.assistant_ops import (
    ALLOWED_REPAIR_ACTIONS,
    MAX_CONTEXT_CHARS,
    AssistantIncidentService,
    parse_incident_payload,
)
from benchy.hashing import canonical_json
from benchy.onboarding.assistant import (
    AssistantLimits,
    AssistantRequest,
    AssistantUnavailable,
    SetupAssistant,
)
from benchy.states import FailureClass, TrialState, Verdict


class ScriptedAssistant(SetupAssistant):
    """Uses the real SetupAssistant budget/parse path with scripted stdout."""

    kind = "fake"

    def __init__(self, *, text: str = "", error: Exception | None = None):
        super().__init__(model="fake-model", limits=AssistantLimits())
        self.text = text
        self.error = error
        self.requests: list[AssistantRequest] = []

    def _invoke(self, request: AssistantRequest):
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return self.text, {"prompt_tokens": 21, "completion_tokens": 13}


def _promote_trial(
    context,
    trial,
    *,
    state: TrialState = TrialState.VERDICT,
    verdict: Verdict | None = Verdict.FAIL,
    failure_class: FailureClass = FailureClass.MODEL_FAIL,
    excluded: bool = False,
    exclude_reason: str = "",
    verification: dict | None = None,
) -> None:
    trial.state = state
    trial.verdict = verdict
    trial.failure_class = failure_class
    trial.excluded = excluded
    trial.exclude_reason = exclude_reason
    trial.attempts = 1
    trial.verification = dict(verification or {})
    context.store.save_trial(trial)


def _failed_run(context, run_factory, monkeypatch):
    """A run with one failed trial, one excluded trial, and secret-bearing logs."""
    monkeypatch.delenv("BENCHY_SETUP_ASSISTANT", raising=False)
    run = run_factory(trials_per_task=2, start=True)
    trials = context.store.list_trials(run.run_id)
    assert len(trials) >= 2
    failed, excluded = trials[0], trials[1]

    _promote_trial(
        context,
        failed,
        failure_class=FailureClass.MODEL_FAIL,
        verification={
            "verdict": "FAIL",
            "failure_class": "MODEL_FAIL",
            "confidence": "2/2 FAIL",
            "repeats": [
                {
                    "repeat": 1,
                    "verdict": "FAIL",
                    "exit_code": 1,
                    "command": "pytest -q",
                    "output": (
                        "Authorization: Bearer sk-livesecret1234567890\n"
                        "OPENAI_API_KEY=sk-livesecret1234567890\n"
                        "assert 1 == 2"
                    ),
                }
            ],
        },
    )
    _promote_trial(
        context,
        excluded,
        state=TrialState.DEAD,
        verdict=None,
        failure_class=FailureClass.INFRA_ENV,
        excluded=True,
        exclude_reason=(
            "INFRA_ENV: sandbox setup failed with OPENAI_API_KEY=sk-livesecret1234567890"
        ),
        verification={"failure_class": "INFRA_ENV", "excluded": True},
    )
    recovery = dict(context.store.get_run(run.run_id).recovery or {})
    recovery["guardian"] = [
        {
            "level": "warn",
            "code": "TASK_ALL_FAIL",
            "detail": f"{failed.task_id}: all 1 scored trials failed",
            "trial_id": failed.trial_id,
            "task_id": failed.task_id,
        },
        {
            "level": "critical",
            "code": "MISSING_EVIDENCE",
            "detail": "1 terminal trial has no evidence refs",
            "trial_id": excluded.trial_id,
            "task_id": excluded.task_id,
        },
    ]
    recovery["retries"] = 1
    recovery["bundle"] = {
        "path": "/tmp/bundle",
        "api_token": "sk-livesecret1234567890",
    }
    context.store.set_run_recovery(run.run_id, recovery)
    context.store.append_event(
        run.run_id,
        "trial.exception",
        {"type": "RuntimeError", "message": "token=sk-livesecret1234567890"},
        trial_id=failed.trial_id,
    )
    context.store.append_event(
        run.run_id,
        "sandbox.log",
        {"chunk": "raw agent transcript " * 10_000, "stream": "agent"},
        trial_id=failed.trial_id,
    )
    return run, failed, excluded


def _diagnosis_payload(trial_id: str, task_id: str) -> dict:
    return {
        "summary": "One trial failed reproducibly while another lost its environment.",
        "severity": "warning",
        "likely_cause": (
            "The failed trial reproduced the model failure, while the excluded trial "
            "points at sandbox environment setup."
        ),
        "evidence": [
            f"trial:{trial_id} failure_class=MODEL_FAIL",
            "guardian:TASK_ALL_FAIL",
            "guardian:MISSING_EVIDENCE",
        ],
        "recommended_actions": [
            {
                "type": "PAUSE",
                "reason": "pause is not an allowed copilot repair",
                "confidence": 0.9,
            },
            {
                "type": "RESTART_TRIAL",
                "trial_id": trial_id,
                "reason": "retry the reproducible failure in a fresh sandbox",
                "confidence": 0.8,
            },
            {
                "type": "QUARANTINE_TASK",
                "task_id": "task-does-not-exist",
                "reason": "unknown task must be dropped",
                "confidence": 0.7,
            },
            {
                "type": "PROPOSE_RECIPE_PATCH",
                "task_id": task_id,
                "reason": "review the task/verifier contract before the next run",
                "confidence": 0.55,
            },
        ],
        "needs_human": False,
        "confidence": 0.82,
        "next_checks": ["inspect the verifier repeat output", "compare env digests"],
    }


def test_incident_context_is_redacted_bounded_and_grounded(
    context, run_factory, monkeypatch
):
    run, failed, excluded = _failed_run(context, run_factory, monkeypatch)
    service = AssistantIncidentService(context)

    incident_context = service.build_context(
        context.store.get_run(run.run_id),
        trial=context.store.get_trial(failed.trial_id),
        focus="why did this trial fail?",
    )
    encoded = canonical_json(incident_context)

    assert len(encoded) <= MAX_CONTEXT_CHARS
    assert "sk-livesecret" not in encoded
    assert "ghp_" not in encoded
    assert "Bearer sk-" not in encoded
    assert "raw agent transcript" not in encoded
    assert incident_context["run"]["run_id"] == run.run_id
    assert incident_context["denominator"]["trials"] >= 2
    assert incident_context["denominator"]["excluded"] >= 1
    assert incident_context["failure_classes"]["INFRA_ENV"] >= 1
    assert incident_context["selected_trial"]["trial_id"] == failed.trial_id
    assert incident_context["failure_classes"]["MODEL_FAIL"] >= 1
    assert any(
        signal["code"] == "MISSING_EVIDENCE"
        for signal in incident_context["guardian"]["signals"]
    )
    assert incident_context["exclusions"]
    assert incident_context["verifier_snippets"]
    assert incident_context["report_excerpt"] or incident_context["report_excerpt"] == {}
    assert incident_context["recovery_audit"]["retries"] == 1
    assert incident_context["recovery_audit"]["bundle"]["api_token"] == "<redacted>"
    assert any(
        event["kind"] == "sandbox.log"
        and event["data"].get("omitted")
        for event in incident_context["recent_events"]
    )


def test_incident_parses_schema_filters_actions_and_never_executes(
    context, run_factory, monkeypatch
):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)
    payload = _diagnosis_payload(failed.trial_id, failed.task_id)
    envelope = {
        "type": "result",
        "result": "```json\n" + json.dumps(payload) + "\n```",
    }
    fake = ScriptedAssistant(text=json.dumps(envelope))
    service = AssistantIncidentService(context, assistant=fake)
    before_actions = len(context.store.list_actions(run.run_id))

    incident = service.diagnose(
        run_id=run.run_id, trial_id=failed.trial_id, focus="diagnose this failure"
    )

    assert incident.status == "PROPOSED"
    assert incident.mode == "assistant"
    assert incident.assistant["used"] is True
    assert incident.assistant["kind"] == "fake"
    assert incident.diagnosis["needs_human"] is True  # forced proposal-only
    assert incident.diagnosis["severity"] == "warning"
    assert incident.diagnosis["evidence"]
    action_types = {
        item["type"] for item in incident.diagnosis["recommended_actions"]
    }
    assert action_types == {"RESTART_TRIAL", "PROPOSE_RECIPE_PATCH"}
    assert action_types <= ALLOWED_REPAIR_ACTIONS
    filtered_types = {
        item.get("type") for item in incident.filtered_actions
    }
    assert "PAUSE" in filtered_types
    assert "QUARANTINE_TASK" in filtered_types
    assert incident.executed_actions == []
    assert len(context.store.list_actions(run.run_id)) == before_actions

    stored = context.store.get_assistant_incident(incident.incident_id)
    assert stored.to_dict()["proposal_only"] is True
    assert stored.diagnosis["summary"] == payload["summary"]
    agent = context.store.get_agent_run(incident.agent_run_id)
    assert agent.kind == "assistant_incident"
    assert agent.trace_sha == incident.trace_sha
    trace_text = context.artifacts.get_text(incident.trace_sha)
    assert "executed_actions" in trace_text
    assert "sk-livesecret" not in trace_text
    assert fake.requests and fake.requests[0].parser is parse_incident_payload
    assert "recommended_actions" in fake.requests[0].schema["required"]


def test_unavailable_assistant_falls_back_to_deterministic_signals(
    context, run_factory, monkeypatch
):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)
    fake = ScriptedAssistant(
        error=AssistantUnavailable("claude CLI is not installed or not on PATH")
    )
    service = AssistantIncidentService(context, assistant=fake)

    incident = service.diagnose(run_id=run.run_id, trial_id=failed.trial_id)

    assert incident.status == "FALLBACK"
    assert incident.mode == "deterministic"
    assert incident.assistant["used"] is False
    assert "not installed" in incident.error
    assert incident.diagnosis["needs_human"] is True
    assert incident.diagnosis["confidence"] <= 0.35
    assert incident.diagnosis["evidence"]
    assert any(
        item.startswith("guardian:")
        for item in incident.diagnosis["evidence"]
    )
    assert incident.diagnosis["likely_cause"].startswith(
        ("Deterministic evidence points to", "No deterministic")
    )
    assert incident.executed_actions == []


def test_low_confidence_assistant_falls_back(context, run_factory, monkeypatch):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)
    payload = _diagnosis_payload(failed.trial_id, failed.task_id)
    payload["confidence"] = 0.2
    fake = ScriptedAssistant(text=json.dumps(payload))
    service = AssistantIncidentService(context, assistant=fake)

    incident = service.diagnose(run_id=run.run_id, trial_id=failed.trial_id)

    assert incident.status == "FALLBACK"
    assert incident.mode == "deterministic"
    assert "below" in incident.error
    assert incident.diagnosis["needs_human"] is True
    assert incident.diagnosis["evidence"]


def test_invalid_schema_falls_back_without_fake_diagnosis(
    context, run_factory, monkeypatch
):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)
    fake = ScriptedAssistant(
        text=json.dumps(
            {
                "summary": "oops",
                "severity": "warning",
                "likely_cause": "unknown",
                "evidence": [],
                "recommended_actions": [],
                "needs_human": False,
                "confidence": "high",
                "next_checks": [],
            }
        )
    )
    service = AssistantIncidentService(context, assistant=fake)

    incident = service.diagnose(run_id=run.run_id, trial_id=failed.trial_id)

    assert incident.status == "FALLBACK"
    assert "schema validation" in incident.error
    assert incident.diagnosis["likely_cause"]
    assert incident.diagnosis["evidence"]


def test_api_create_get_list_and_missing_run(
    api_client, context, run_factory, monkeypatch
):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)
    payload = _diagnosis_payload(failed.trial_id, failed.task_id)
    fake = ScriptedAssistant(text=json.dumps(payload))

    def fake_resolve(selection, **kwargs):
        info = fake.describe()
        info.update({"selected": "fake", "available": True, "reason": ""})
        return fake, info

    monkeypatch.setattr(
        "benchy.assistant_ops.resolve_setup_assistant", fake_resolve
    )

    created = api_client.post(
        "/api/v1/assistant/incidents",
        json={
            "run_id": run.run_id,
            "trial_id": failed.trial_id,
            "assistant_harness": "builtin",
            "focus": "diagnose the failed trial",
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["proposal_only"] is True
    assert body["status"] == "PROPOSED"
    assert body["diagnosis"]["summary"] == payload["summary"]
    assert body["executed_actions"] == []
    incident_id = body["incident_id"]

    fetched = api_client.get(f"/api/v1/assistant/incidents/{incident_id}")
    assert fetched.status_code == 200
    assert fetched.json()["incident_id"] == incident_id
    assert fetched.json()["context"]["run"]["run_id"] == run.run_id

    listed = api_client.get(
        "/api/v1/assistant/incidents", params={"run_id": run.run_id}
    )
    assert listed.status_code == 200
    body = listed.json()
    assert body["next_cursor"] is None
    assert [item["incident_id"] for item in body["items"]] == [incident_id]
    # List responses are compact and do not repeat the full context.
    assert "context" not in body["items"][0]
    assert body["items"][0]["context_summary"]["trials"] >= 2

    missing = api_client.post(
        "/api/v1/assistant/incidents", json={"run_id": "run_missing"}
    )
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")

    unknown = api_client.get("/api/v1/assistant/incidents/inc_missing")
    assert unknown.status_code == 404


def test_api_unavailable_assistant_returns_grounded_fallback(
    api_client, context, run_factory, monkeypatch
):
    run, failed, _ = _failed_run(context, run_factory, monkeypatch)

    def fake_resolve(selection, **kwargs):
        return None, {
            "kind": "builtin",
            "selected": "builtin",
            "label": "deterministic-scanner",
            "available": False,
            "reason": "builtin assistant is not configured: set BENCHY_SETUP_BASE_URL",
        }

    monkeypatch.setattr(
        "benchy.assistant_ops.resolve_setup_assistant", fake_resolve
    )

    response = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": failed.trial_id},
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "FALLBACK"
    assert body["mode"] == "deterministic"
    assert body["assistant"]["used"] is False
    assert "not configured" in body["error"]
    assert body["diagnosis"]["evidence"]
    assert body["diagnosis"]["needs_human"] is True
    assert body["executed_actions"] == []
