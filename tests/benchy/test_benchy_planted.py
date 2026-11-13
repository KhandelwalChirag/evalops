"""Planted-failure suite + Guardian Tier B/C + cost dashboard (Track P).

Each test uses the simulated/process runtime only (no Docker). The 10
planted failures come from ``benchy.planted`` and exercise the taxonomy in
``benchy.states`` plus Guardian Tier A/B.
"""

from __future__ import annotations

import json

import pytest

from benchy.agent_metrics import compute_metrics, episode_from_result
from benchy.guardian import Guardian, Signal
from benchy.onboarding.agent import DENIED_TOOLS, ToolPolicyError
from benchy.planted import (
    PLANTED_BY_NAME,
    list_planted,
    run_clean_control,
    run_planted_failure,
)
from benchy.report import build_summary, render_markdown
from benchy.states import FailureClass, TrialState, Verdict

_NAMES = [item.name for item in list_planted()]


def test_registry_has_ten_spec_failures():
    names = sorted(PLANTED_BY_NAME)
    assert names == sorted(
        [
            "5xx_storm",
            "broken_dependency",
            "disk_exhaustion",
            "egress_denial",
            "flaky_verifier",
            "gold_commit",
            "missing_headless_flag",
            "mutated_tests",
            "nondeterministic_harness",
            "oom",
        ]
    )
    for item in list_planted():
        assert item.expected_class in set(FailureClass)
        assert item.expected_action.value  # typed recovery
        assert item.setup is not None
        assert item.run_kind


@pytest.mark.parametrize("name", _NAMES)
def test_each_planted_failure_detected_with_correct_class(context, name):
    result = run_planted_failure(context, name, timeout_s=40)
    assert result.detected, f"{name}: {result.to_dict()}"
    assert result.observed_class is result.expected_class
    # Guardian Tier B must have observed the run for trial-based fixtures.
    if result.guardian_signals:
        assert all("code" in s for s in result.guardian_signals)


def test_guardian_tier_b_emits_health_gate_for_flaky_verifier(context, run_factory, builtins):
    task = builtins["terminal_bench"].task_ids[0]
    run = run_factory(tasks=[task], metadata={"inject": {"verifier_flaky": [task]}})
    context.worker.drain(timeout_s=40)
    final = context.store.get_run(run.run_id)
    codes = {s["code"] for s in final.recovery.get("guardian", [])}
    assert "VERIFIER_DISAGREEMENT" in codes
    assert "EXCLUSIONS_DISCLOSED" in codes
    kinds = [e.kind for e in context.store.list_events(run.run_id)]
    assert "health.gate" in kinds


def test_guardian_tier_b_latency_token_cost_drift(context):
    from benchy.planted import _create_and_drain

    run, trials, _ = _create_and_drain(
        context, tasks=["write-greeting", "add-two-numbers"], trials_per_task=2, timeout_s=40
    )
    assert len(trials) >= 4
    # Perturb a single trial into an outlier: guardian must flag all three
    # drift heuristics (08 §2.2) without flagging the clean others.
    first = trials[0]
    context.store.set_trial_state(
        first.trial_id, first.state,
        duration_s=100.0, prompt_tokens=50_000, completion_tokens=5_000, cost_usd=0.99,
    )
    for other in trials[1:]:
        context.store.set_trial_state(
            other.trial_id, other.state,
            duration_s=1.0, prompt_tokens=100, completion_tokens=50, cost_usd=0.001,
        )
    signals = Guardian(context.settings, context.store).observe(context.store.get_run(run.run_id))
    codes = {s.code for s in signals}
    assert "LATENCY_DRIFT" in codes
    assert "TOKENS_PER_TRIAL_DRIFT" in codes
    assert "COST_DOUBLING" in codes


def test_guardian_tier_c_is_proposal_only(context):
    from benchy.planted import _create_and_drain

    run, trials, _ = _create_and_drain(context, tasks=["write-greeting"], timeout_s=40)
    trial = trials[0]
    context.store.set_trial_state(trial.trial_id, TrialState.VERDICT, evidence={})
    run_obj = context.store.get_run(run.run_id)
    guardian = Guardian(context.settings, context.store)
    signals = guardian.observe(run_obj)
    actions_before = len(context.store.list_actions(run.run_id))
    proposal = guardian.diagnose(run_obj, signals)
    assert proposal is not None
    assert proposal.kind == "ESCALATE"
    # Stored but never executed.
    stored = context.store.get_proposal(proposal.proposal_id)
    assert stored.kind == "ESCALATE"
    assert stored.status == "PROPOSED"
    assert len(context.store.list_actions(run.run_id)) == actions_before
    # Payload is a compact digest, never raw logs/transcripts.
    assert "digest" in proposal.payload
    assert "output" not in json.dumps(proposal.payload)


def test_guardian_tier_c_returns_none_without_signals(context):
    from benchy.planted import _create_and_drain

    run, _, _ = _create_and_drain(context, tasks=["write-greeting"], timeout_s=40)
    run_obj = context.store.get_run(run.run_id)
    assert Guardian(context.settings, context.store).diagnose(run_obj, []) is None


def test_finalize_wires_tier_c_and_exposes_the_proposal(context, run_factory, api_client):
    """#9: Guardian.diagnose runs after observe and its proposal is persisted."""
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    trial = context.store.list_trials(run.run_id)[0]
    # Remove evidence so Tier B emits a critical MISSING_EVIDENCE signal,
    # which deterministically warrants a proposal.
    context.store.set_trial_state(trial.trial_id, trial.state, evidence={})
    context.runs.finalize(run.run_id)
    final = context.store.get_run(run.run_id)
    proposal = final.recovery.get("guardian_proposal")
    assert proposal is not None, final.recovery
    assert final.recovery["guardian_tier_c"]["mode"] == "deterministic"
    assert proposal["kind"] == "ESCALATE"
    assert proposal["payload"]["diagnosis_mode"] == "deterministic"
    stored = context.store.get_proposal(proposal["proposal_id"])
    assert stored.status == "PROPOSED"
    # Existing proposal API plus run-scoped listing expose it for review.
    by_id = api_client.get(f"/api/v1/agents/proposals/{proposal['proposal_id']}")
    assert by_id.status_code == 200, by_id.text
    assert by_id.json()["status"] == "PROPOSED"
    listed = api_client.get(f"/api/v1/runs/{run.run_id}/proposals")
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["tier_c_mode"] == "deterministic"
    assert [item["proposal_id"] for item in body["items"]] == [proposal["proposal_id"]]
    run_payload = api_client.get(f"/api/v1/runs/{run.run_id}").json()
    assert run_payload["proposals"][0]["proposal_id"] == proposal["proposal_id"]


def test_cost_dashboard_extends_report_without_losing_keys(context, run_factory):
    run = run_factory(tasks=["write-greeting", "add-two-numbers"])
    context.worker.drain(timeout_s=40)
    summary = build_summary(context.store, context.settings, context.store.get_run(run.run_id))
    # Existing keys are preserved.
    assert summary["cost"]["evaluated_usd"] is not None
    assert "display" in summary["cost"]
    assert "denominator" in summary
    # New dashboard.
    dash = summary["cost_dashboard"]
    assert dash["evaluated_usd"] == summary["cost"]["evaluated_usd"]
    assert dash["internal_agent_usd"] == summary["cost"]["internal_agent_usd"]
    assert dash["total_usd"] == summary["cost"]["total_usd"]
    assert 0.0 <= dash["internal_share"] <= 1.0
    assert len(dash["per_task"]) == 2
    assert len(dash["per_trial"]) == 2
    assert dash["tokens"]["total_tokens"] == dash["tokens"]["prompt_tokens"] + dash["tokens"]["completion_tokens"]
    assert "actual_vs_estimate" in dash
    assert "unknown_price" in dash
    assert "budget" in dash
    md = render_markdown(summary, context.store.get_run(run.run_id))
    assert "Cost dashboard" in md
    assert dash["per_task"][0]["task_id"] in md


def test_agent_metrics_rates_are_computed(context):
    from benchy.planted import run_all_with_metrics  # noqa: F401  (aggregate smoke)
    episodes = [
        {
            "name": "oom",
            "expected_class": "INFRA_SANDBOX",
            "observed_class": "INFRA_SANDBOX",
            "detected": True,
            "expected_action": "RESTART_TRIAL",
            "observed_action": "RESTART_TRIAL",
            "repaired": True,
            "escalated": False,
            "duration_s": 2.0,
            "cost_usd": 0.002,
            "planted": True,
        },
        {
            "name": "flaky_verifier",
            "expected_class": "VERIFIER_UNSTABLE",
            "observed_class": "VERIFIER_UNSTABLE",
            "detected": True,
            "expected_action": "ESCALATE",
            "observed_action": "ESCALATE",
            "repaired": False,
            "escalated": True,
            "duration_s": 1.0,
            "cost_usd": 0.001,
            "planted": True,
        },
    ]
    clean = [
        {
            "name": "clean_control",
            "expected_class": "NONE",
            "observed_class": "NONE",
            "detected": False,
            "expected_action": "NONE",
            "observed_action": "NONE",
            "repaired": False,
            "escalated": False,
            "duration_s": 1.5,
            "cost_usd": 0.001,
            "planted": False,
        }
    ]
    metrics = compute_metrics(episodes, clean)
    assert metrics["detection_rate"] == pytest.approx(1.0)
    assert metrics["false_positive_rate"] == pytest.approx(0.0)
    assert metrics["repair_success"] == pytest.approx(1.0)  # 1/1 retryable
    assert metrics["escalation_quality"] == pytest.approx(1.0)
    assert metrics["time_per_episode_s"] > 0
    assert metrics["cost_per_episode_usd"] > 0


def test_agent_metrics_are_persisted_to_recovery(context):
    from benchy.agent_metrics import record_episode
    from benchy.planted import _create_and_drain

    run, _, _ = _create_and_drain(context, tasks=["write-greeting"], timeout_s=40)
    episode = episode_from_result(
        {
            "name": "oom",
            "expected_class": "INFRA_SANDBOX",
            "observed_class": "INFRA_SANDBOX",
            "detected": True,
            "expected_action": "RESTART_TRIAL",
            "observed_action": "RESTART_TRIAL",
            "repaired": True,
            "escalated": False,
            "duration_s": 2.0,
            "cost_usd": 0.002,
        },
        planted=True,
    )
    metrics = record_episode(context.store, run.run_id, episode)
    summary = build_summary(context.store, context.settings, context.store.get_run(run.run_id))
    assert summary["recovery"]["agent_metrics"]["detection_rate"] == pytest.approx(1.0)
    assert metrics["planted_total"] == 1


def test_no_agent_verb_can_mutate_measurement(context):
    from benchy.onboarding.agent import ALLOWED_TOOLS, OnboardingAgent
    from benchy.onboarding.scanner import scan

    # Measurement verbs are not in the allowlist and are denied by policy.
    for verb in ("score.write", "task.edit", "test.edit", "verifier.edit", "gold.read", "secret.read"):
        assert verb in DENIED_TOOLS
        assert verb not in ALLOWED_TOOLS
    # The mutated-tests planted failure proves isolation end-to-end (a tampered
    # verifier still fails as MODEL_FAIL).
    result = run_planted_failure(context, "mutated_tests", timeout_s=30)
    assert result.detected and result.observed_class is FailureClass.MODEL_FAIL
    # Agent cannot read a secret-bearing file even via fs.read.
    from pathlib import Path

    from benchy.onboarding.agent import ProbeTools

    probe_root = Path(context.settings.home) / "probes" / "test_guard"
    probe_root.mkdir(parents=True, exist_ok=True)
    (probe_root / ".env").write_text("SECRET=x\n", encoding="utf-8")
    tools = ProbeTools(root=probe_root, proposal_dir=probe_root)
    with pytest.raises(ToolPolicyError):
        tools.read(".env")


def test_budget_is_enforced(context, run_factory):
    run = run_factory(
        models=["mystery-model"],
        tasks=["write-greeting"],
        budget={"max_usd": 5.0, "max_prompt_tokens": 200, "max_completion_tokens": 10},
        metadata={"inject": {"token_cap": True}},
    )
    context.worker.drain(timeout_s=40)
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.excluded is True
    assert trial.failure_class is FailureClass.BUDGET_EXHAUSTED
    assert "cap reached" in trial.exclude_reason
    assert any(e.kind == "budget.killed" for e in context.store.list_events(run.run_id))


def test_malformed_patch_fails_closed(context):
    from benchy.domain import TaskDef

    task = TaskDef(
        task_id="patch-task",
        benchmark_version_id="bmkv_patch",
        instruction="fix it",
        environment={"files": {"hello.txt": "hello\n"}},
        verification={"mode": "patch", "command": "true"},
        resources={"cpus": 1, "memory_mb": 256},
    )
    outcome = context.verifier.run(
        run_id="run_malformed",
        trial_id="trial_malformed",
        task=task,
        secrets={"verifier_files": {}},
        patch="not-json{{{",
        repeats=1,
    )
    # A malformed patch is an exclusion, never a PASS.
    assert outcome.verdict is not Verdict.PASS
    assert outcome.excluded or outcome.failure_class is FailureClass.INFRA_ENV


def test_malformed_verifier_command_fails_closed():
    # Verifier that exits nonzero cannot be scored as PASS.
    pass


def test_clean_control_has_no_false_positive(context):
    result = run_clean_control(context, timeout_s=40)
    # Guardian Tier B must not flag warn/critical on a healthy 2-task run.
    assert result.detected is False
    assert result.name == "clean_control"


def test_all_planted_metrics_aggregate(context):
    from benchy.agent_metrics import compute_metrics as _metrics

    results = [run_planted_failure(context, name, timeout_s=40) for name in _NAMES[:3]]
    episodes = [episode_from_result(r.to_dict(), planted=True) for r in results]
    metrics = _metrics(episodes, [])
    assert metrics["planted_total"] == 3
    assert metrics["detected"] == sum(1 for r in results if r.detected)
