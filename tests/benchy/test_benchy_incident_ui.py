"""OSS-003: assistant incident UI, approval audit, and trace viewer.

Backend flows use the real FastAPI app, the shared simulated context, and a
scripted assistant adapter (no network, Docker, or worker). The web checks are
static/DOM-contract tests because Playwright is not a project dependency; they
pin the controls, API calls, proposal-only copy, and the safe trace renderer.
"""

from __future__ import annotations

import json
from pathlib import Path

from benchy.onboarding.assistant import (
    AssistantLimits,
    AssistantRequest,
    SetupAssistant,
)
from benchy.states import FailureClass, TrialState, Verdict

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"
APP = (WEB / "assets" / "app.js").read_text(encoding="utf-8")


class ScriptedAssistant(SetupAssistant):
    """A local fake that still exercises the real budget/parse path."""

    kind = "fake"

    def __init__(self, *, text: str = ""):
        super().__init__(model="fake-model", limits=AssistantLimits())
        self.text = text
        self.requests: list[AssistantRequest] = []

    def _invoke(self, request: AssistantRequest):
        self.requests.append(request)
        return self.text, {"prompt_tokens": 31, "completion_tokens": 17}


def _failed_run(context, run_factory, monkeypatch):
    monkeypatch.delenv("BENCHY_SETUP_ASSISTANT", raising=False)
    run = run_factory(trials_per_task=1, start=True)
    trial = context.store.list_trials(run.run_id)[0]
    trial.state = TrialState.VERDICT
    trial.verdict = Verdict.FAIL
    trial.failure_class = FailureClass.MODEL_FAIL
    trial.attempts = 1
    trial.verification = {
        "verdict": "FAIL",
        "failure_class": "MODEL_FAIL",
        "confidence": "2/2 FAIL",
        "repeats": [{"repeat": 1, "verdict": "FAIL", "exit_code": 1}],
    }
    context.store.save_trial(trial)
    recovery = dict(context.store.get_run(run.run_id).recovery or {})
    recovery["guardian"] = [
        {
            "level": "warn",
            "code": "TASK_ALL_FAIL",
            "detail": f"{trial.task_id}: all 1 scored trials failed",
            "trial_id": trial.trial_id,
            "task_id": trial.task_id,
        }
    ]
    context.store.set_run_recovery(run.run_id, recovery)
    return run, trial


def _payload(trial, *, confidence: float = 0.86, secret: bool = False) -> dict:
    reason = "retry the reproducible failure in a fresh sandbox"
    if secret:
        reason += " with OPENAI_API_KEY=sk-livesecret1234567890"
    return {
        "summary": "The only trial failed reproducibly.",
        "severity": "warning",
        "likely_cause": "A model failure reproduced on every verification repeat.",
        "evidence": [
            f"trial:{trial.trial_id} failure_class=MODEL_FAIL",
            "guardian:TASK_ALL_FAIL",
        ],
        "recommended_actions": [
            {
                "type": "RESTART_TRIAL",
                "trial_id": trial.trial_id,
                "reason": reason,
                "confidence": 0.82,
            },
            {
                "type": "PROPOSE_RECIPE_PATCH",
                "task_id": trial.task_id,
                "reason": "review the task contract before the next run",
                "confidence": 0.6,
            },
        ],
        "needs_human": False,
        "confidence": confidence,
        "next_checks": ["inspect the verifier repeat output"],
    }


def _install_fake(monkeypatch, payload: dict) -> ScriptedAssistant:
    fake = ScriptedAssistant(text=json.dumps(payload))

    def fake_resolve(selection, **kwargs):
        info = fake.describe()
        info.update({"selected": "fake", "available": True, "reason": ""})
        return fake, info

    monkeypatch.setattr("benchy.assistant_ops.resolve_setup_assistant", fake_resolve)
    return fake


# ---------------------------------------------------------------------------
# API flows
# ---------------------------------------------------------------------------


def test_low_confidence_is_filtered_and_never_executes(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial, confidence=0.2))

    created = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    )
    assert created.status_code == 201, created.text
    incident = created.json()

    assert incident["status"] == "FALLBACK"
    assert incident["mode"] == "deterministic"
    assert incident["assistant"]["used"] is False
    assert "below" in incident["error"]
    assert incident["diagnosis"]["confidence"] <= 0.35
    assert incident["diagnosis"]["needs_human"] is True
    assert incident["proposal_only"] is True
    assert incident["executed_actions"] == []

    # The low-confidence model answer was not treated as a diagnosis and no
    # run action exists until a human approves one.
    assert context.store.list_actions(run.run_id) == []
    fetched = api_client.get(
        f"/api/v1/assistant/incidents/{incident['incident_id']}"
    ).json()
    assert fetched["executed_actions"] == []
    assert fetched["approvals"] == []
    assert fetched["rejections"] == []


def test_approve_action_uses_run_actions_and_records_actor(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial))

    incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    ).json()
    assert incident["status"] == "PROPOSED"
    assert context.store.list_actions(run.run_id) == []

    approved = api_client.post(
        f"/api/v1/runs/{run.run_id}/actions",
        json={
            "type": "RESTART_TRIAL",
            "trial_id": trial.trial_id,
            "reason": "approved incident repair",
            "actor": "alice@example.com",
            "incident_id": incident["incident_id"],
        },
        headers={"Idempotency-Key": "oss-003-approve"},
    )
    assert approved.status_code == 200, approved.text
    last = approved.json()["last_action"]
    assert last["type"] == "RESTART_TRIAL"
    assert last["actor"] == {"type": "human", "id": "alice@example.com"}
    assert last["payload"]["approved_incident_id"] == incident["incident_id"]
    assert last["payload"]["source"] == "incident_approval"
    assert last["status"] == "SUCCEEDED"

    actions = context.store.list_actions(run.run_id)
    assert len(actions) == 1
    assert actions[0].reason == "approved incident repair"

    # The approver is also on the run event audit trail.
    succeeded = context.store.list_events(run.run_id, kind="action.succeeded")
    assert succeeded and succeeded[-1].actor["id"] == "alice@example.com"

    fetched = api_client.get(
        f"/api/v1/assistant/incidents/{incident['incident_id']}"
    ).json()
    assert fetched["proposal_only"] is True
    assert fetched["executed_actions"] == []
    assert len(fetched["approvals"]) == 1
    approval = fetched["approvals"][0]
    assert approval["type"] == "RESTART_TRIAL"
    assert approval["actor"]["id"] == "alice@example.com"
    assert approval["reason"] == "approved incident repair"


def test_actor_defaults_to_local_and_actions_stay_explicit(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial))
    incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    ).json()

    quarantined = api_client.post(
        f"/api/v1/runs/{run.run_id}/actions",
        json={
            "type": "RESTART_TRIAL",
            "trial_id": trial.trial_id,
            "reason": "retry without naming an approver",
            "incident_id": incident["incident_id"],
        },
    )
    assert quarantined.status_code == 200, quarantined.text
    assert quarantined.json()["last_action"]["actor"]["id"] == "local"


def test_approval_must_match_the_incident_recommendation(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial))
    incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    ).json()

    # PAUSE is never a copilot recommendation.
    refused = api_client.post(
        f"/api/v1/runs/{run.run_id}/actions",
        json={
            "type": "PAUSE",
            "reason": "not recommended",
            "actor": "mallory",
            "incident_id": incident["incident_id"],
        },
    )
    assert refused.status_code == 422

    # The action must target the recommended trial.
    wrong_target = api_client.post(
        f"/api/v1/runs/{run.run_id}/actions",
        json={
            "type": "RESTART_TRIAL",
            "trial_id": "trial_not_in_this_run",
            "reason": "wrong target",
            "actor": "mallory",
            "incident_id": incident["incident_id"],
        },
    )
    assert wrong_target.status_code == 422
    assert context.store.list_actions(run.run_id) == []

    # An incident from another run cannot authorize this run's action.
    other, other_trial = _failed_run(context, run_factory, monkeypatch)
    other_incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": other.run_id, "trial_id": other_trial.trial_id},
    ).json()
    mismatch = api_client.post(
        f"/api/v1/runs/{run.run_id}/actions",
        json={
            "type": "RESTART_TRIAL",
            "trial_id": trial.trial_id,
            "reason": "cross-run",
            "actor": "mallory",
            "incident_id": other_incident["incident_id"],
        },
    )
    assert mismatch.status_code == 404
    assert context.store.list_actions(run.run_id) == []


def test_reject_records_reviewer_and_never_executes(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial))
    incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    ).json()

    rejected = api_client.post(
        f"/api/v1/assistant/incidents/{incident['incident_id']}:reject",
        json={"reason": "not the right repair", "actor": "bob"},
        headers={"Idempotency-Key": "oss-003-reject"},
    )
    assert rejected.status_code == 200, rejected.text
    body = rejected.json()
    assert body["decision"] == "REJECTED"
    assert body["actor"]["id"] == "bob"
    assert body["proposal_only"] is True
    assert body["executed_actions"] == []
    assert context.store.list_actions(run.run_id) == []

    fetched = api_client.get(
        f"/api/v1/assistant/incidents/{incident['incident_id']}"
    ).json()
    assert fetched["proposal_only"] is True
    assert fetched["executed_actions"] == []
    assert fetched["approvals"] == []
    assert len(fetched["rejections"]) == 1
    assert fetched["rejections"][0]["actor"]["id"] == "bob"


def test_trace_view_exposes_prompt_steps_budgets_and_redactions(
    api_client, context, run_factory, monkeypatch
):
    run, trial = _failed_run(context, run_factory, monkeypatch)
    _install_fake(monkeypatch, _payload(trial, secret=True))
    incident = api_client.post(
        "/api/v1/assistant/incidents",
        json={"run_id": run.run_id, "trial_id": trial.trial_id},
    ).json()

    trace = api_client.get(
        f"/api/v1/assistant/incidents/{incident['incident_id']}/trace"
    )
    assert trace.status_code == 200, trace.text
    payload = trace.json()

    assert payload["proposal_only"] is True
    assert payload["executed_actions"] == []
    assert payload["prompt"]["text"].startswith("Diagnose this Benchy run incident")
    assert len(payload["prompt"]["sha256"]) == 64
    assert payload["steps"] and payload["steps"][0]["kind"] == "decision"
    assert any(step["kind"] == "model" for step in payload["steps"])
    assert payload["tool_calls"]
    assert payload["budgets"]["limits"]["max_prompt_tokens"] == 40_000
    assert payload["budgets"]["prompt_tokens"] == 31
    assert payload["budgets"]["completion_tokens"] == 17
    assert payload["budgets"]["fallback"] is False
    assert payload["redactions"], "secret-bearing recommendation must be disclosed"
    assert any(item["kind"] == "secret" for item in payload["redactions"])
    assert "sk-livesecret" not in json.dumps(payload)
    assert payload["response"]["status"] == "ok"


def test_incident_routes_are_in_the_openapi_contract(api_client):
    schema = api_client.get("/openapi.json").json()
    assert "/api/v1/assistant/incidents/{incident_id}" in schema["paths"]
    assert "/api/v1/assistant/incidents/{incident_id}/trace" in schema["paths"]
    assert "/api/v1/assistant/incidents/{incident_id}:reject" in schema["paths"]


# ---------------------------------------------------------------------------
# Static/DOM contracts for the no-build SPA
# ---------------------------------------------------------------------------


def test_incident_ui_wires_ask_approve_and_trace_controls():
    for control in (
        "data-ask-assistant",
        "data-drawer-ask",
        "data-ask-issue-run",
        "data-incident-approve",
        "data-incident-reject",
        "data-incident-tab",
        "data-incident-open",
        "incident-trace-host",
    ):
        assert control in APP, control

    # Ask on a run, a trial, and an issue all reach the T7 endpoint.
    assert 'api("/assistant/incidents"' in APP
    assert "/assistant/incidents?run_id=" in APP
    assert "data-ask-issue-run" in APP
    # Approval uses the existing run-actions API and names the incident.
    assert "/runs/${encodeURIComponent(incident.run_id)}/actions" in APP
    assert "incident_id: incident.incident_id" in APP
    assert "actor" in APP
    # Trace retrieval.
    assert "/trace`" in APP
    assert "/assistant/incidents/${encodeURIComponent(incident.incident_id)}/trace" in APP
    # The UI states the invariant and the advisory limit honestly.
    assert "Proposal only." in APP
    assert "proposal only" in APP
    assert "Approve action" in APP
    assert "Advisory only" in APP
    assert "no auto-execution" in APP.lower()


def test_trace_viewer_renders_untrusted_content_without_innerHTML():
    start = APP.index("function renderIncidentTrace(")
    end = APP.index("async function loadIncidentTrace(", start)
    segment = APP[start:end]

    assert "document.createElement" in segment
    assert "domText(" in segment
    assert "replaceChildren" in segment
    # The DOM helper that the trace viewer uses writes text nodes, not markup.
    helper_start = APP.index("function domText(")
    helper_end = APP.index("function traceDetails(", helper_start)
    assert "node.textContent = String(text" in APP[helper_start:helper_end]
    # Untrusted prompt/context/response text must never be parsed as HTML.
    assert "innerHTML" not in segment
    for label in ("Prompt", "Steps", "Budgets and usage", "Redactions", "Bounded context", "Assistant response"):
        assert label in segment
    assert "JSON.stringify" in segment


def test_fallback_and_approval_copy_is_honest():
    assert "Deterministic fallback" in APP
    assert "not a model diagnosis" in APP
    assert "self-asserted, not authenticated" in APP
    assert "records the approver" in APP or "records who approved" in APP
    # Executable recommendation types are explicitly bounded.
    assert 'const INCIDENT_EXECUTABLE_ACTIONS = new Set(["RESTART_TRIAL", "QUARANTINE_TASK"])' in APP
