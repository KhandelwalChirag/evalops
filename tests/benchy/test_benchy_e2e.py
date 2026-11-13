from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchy.config import Settings
from benchy.context import AppContext
from benchy.demo import run_demo
from benchy.states import FailureClass, RunStatus, TrialState, Verdict


@pytest.fixture
def process_context(tmp_path):
    settings = Settings.load(tmp_path / "home")
    settings.runtime = "process"
    settings.sim_delay = 0.0
    settings.max_workers = 2
    settings.auto_worker = False
    ctx = AppContext.create(settings, runtime="process", start_worker=False)
    try:
        yield ctx
    finally:
        ctx.close()


def test_full_acceptance_demo_from_repo_to_verified_bundle(process_context):
    ctx = process_context
    run = run_demo(ctx, timeout_s=90)
    assert run.status is RunStatus.COMPLETED, run.recovery
    trials = ctx.store.list_trials(run.run_id)
    assert len(trials) == 2
    assert all(t.verdict is Verdict.PASS for t in trials)
    assert all(t.state is TrialState.VERDICT for t in trials)
    # The planted OOM was recovered in a fresh sandbox and disclosed.
    oom_trial = max(trials, key=lambda t: t.attempts)
    assert oom_trial.attempts >= 2
    assert any(a.type.value == "RESTART_TRIAL" for a in ctx.store.list_actions(run.run_id))
    events = ctx.store.list_events(run.run_id)
    assert any(e.kind == "sandbox.oom" for e in events)
    assert any(e.kind == "run.finished" for e in events)
    # Evidence is portable and independently verifiable.
    bundle = Path(run.recovery["bundle"]["path"])
    assert run.recovery["bundle"]["verified"] is True
    result = ctx.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["summary"]["denominator"]["passed"] == 2
    assert manifest["summary"]["denominator"]["excluded"] == 0
    assert manifest["summary"]["verification"]["repeats_per_trial"] == 2
    # No completion is counted twice on a resume pass; a completed run is
    # terminal, so an explicit start is refused rather than silent.
    attempts_before = {t.trial_id: t.attempts for t in trials}
    with pytest.raises(Exception):
        ctx.runs.start(run.run_id)
    attempts_after = {t.trial_id: t.attempts for t in ctx.store.list_trials(run.run_id)}
    assert attempts_after == attempts_before


def test_demo_records_cost_tokens_and_internal_spend(process_context):
    ctx = process_context
    run = run_demo(ctx, timeout_s=90)
    report = ctx.store.get_report(run.run_id)["json"]
    assert report["cost"]["calls"] >= 2
    assert report["cost"]["prompt_tokens"] > 0
    assert report["cost"]["completion_tokens"] > 0
    assert report["cost"]["internal_agent_usd"] >= 0.0
    assert report["cost"]["price_known"] is True


def _docker_available() -> bool:
    from benchy.execution.factory import docker_available

    return docker_available()


@pytest.mark.skipif(not _docker_available(), reason="docker daemon not available")
def test_docker_mode_demo_onboards_harness_and_completes_verified_bundle(tmp_path):
    """Issue #1 regression: BENCHY_RUNTIME=docker must reach the smoke gateway."""
    from benchy.states import ManifestStatus

    settings = Settings.load(tmp_path / "docker-home")
    settings.runtime = "docker"
    settings.sim_delay = 0.0
    settings.max_workers = 2
    settings.auto_worker = False
    ctx = AppContext.create(settings, runtime="docker", start_worker=False)
    try:
        run = run_demo(ctx, timeout_s=300)
        assert run.status is RunStatus.COMPLETED, run.recovery
        harnesses = ctx.store.list_harnesses(ctx.project.project_id)
        assert harnesses
        harness = harnesses[-1]
        assert harness.status is ManifestStatus.FROZEN
        checks = {check["id"]: check for check in harness.gate_report["checks"]}
        assert checks["one_task"]["status"] == "pass", checks["one_task"]["detail"]
        assert checks["gateway_transcript"]["status"] == "pass"
        assert int(checks["gateway_transcript"]["detail"].split()[0]) > 0
        bundle = Path(run.recovery["bundle"]["path"])
        assert ctx.evidence.verify_bundle(bundle).ok
    finally:
        ctx.close()
