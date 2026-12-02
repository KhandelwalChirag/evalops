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


def test_run_checkpoints_are_full_workspace_fsdiff_and_restorable(process_context):
    """#5: real runs capture restorable fsdiff/1 checkpoints, not kind=none."""
    ctx = process_context
    run = run_demo(ctx, timeout_s=90)
    assert run.status is RunStatus.COMPLETED, run.recovery
    trials = ctx.store.list_trials(run.run_id)
    assert trials
    all_checkpoints = ctx.store.list_checkpoints(run.run_id)
    # The planted OOM retry captures a checkpoint before preemption, not only
    # at the final trial boundary.
    assert any(checkpoint.kind == "MID_TRIAL" for checkpoint in all_checkpoints)
    assert all(
        checkpoint.workspace.get("kind") == "fsdiff" for checkpoint in all_checkpoints
    )
    for trial in trials:
        checkpoints = [
            checkpoint
            for checkpoint in all_checkpoints
            if checkpoint.trial_id == trial.trial_id
        ]
        assert checkpoints, f"{trial.trial_id} has no checkpoint"
        # Exercise the product's own selection: "latest" is the last written
        # checkpoint, not the one with the largest wall-clock timestamp.
        latest = ctx.store.latest_checkpoint(trial.trial_id)
        assert latest is not None
        assert latest.workspace.get("kind") == "fsdiff"
        assert latest.env_digest == trial.env_digest
        assert latest.manifest_hash == trial.manifest_hash
        assert latest.resume_mode != "none"
        assert ctx.checkpoints.validate(
            latest, trial.env_digest, trial.manifest_hash
        ).ok
        preview = ctx.handoff().restore_preview(run.run_id, trial.trial_id)
        assert preview["restorable"] is True, preview
        assert preview["restored_count"] >= 1
        expected = "greeting.txt" if trial.task_id == "write-greeting" else "answer.txt"
        assert expected in preview["restored_files"]
    # Stale env/manifest digests fail closed rather than restoring.
    first = trials[0]
    latest = ctx.store.latest_checkpoint(first.trial_id)
    assert latest is not None
    assert not ctx.checkpoints.validate(latest, "0" * 64, first.manifest_hash).ok
    assert not ctx.checkpoints.validate(latest, first.env_digest, "0" * 64).ok


def test_health_blocked_run_returns_a_health_error(api_client, context, frozen_harness, builtins):
    """#19: all-broken tasks are a health error, not CAPACITY_IMPOSSIBLE."""
    bmv = builtins["terminal_bench"]
    context.store.save_task_health(
        bmv.benchmark_version_id,
        "write-greeting",
        "broken",
        "fixture health failure: gold solution does not pass",
        {
            "checks": {
                "reproducible_env": {"status": "pass"},
                "gold_passes": {"status": "fail", "detail": "FAIL"},
                "untouched_env_fails": {"status": "pass"},
            }
        },
    )
    response = api_client.post(
        "/api/v1/runs",
        json={
            "harness_manifest_id": frozen_harness.manifest_id,
            "benchmark_version_id": bmv.benchmark_version_id,
            "arms": [
                {
                    "benchmark_version_id": bmv.benchmark_version_id,
                    "model_ids": ["fixture-model"],
                }
            ],
            "task_ids": ["write-greeting"],
            "budget": {"max_usd": 5.0},
        },
    )
    assert response.status_code == 201, response.text
    run_id = response.json()["run_id"]
    started = api_client.post(f"/api/v1/runs/{run_id}:start", json={"reason": "test"})
    assert started.status_code == 422, started.text
    payload = started.json()
    assert payload["code"] == "HEALTH_BLOCKED"
    assert payload["type"].endswith("/health_blocked")
    assert payload["title"] == "No healthy tasks"
    assert "write-greeting" in payload["detail"]
    assert "benchmarks health" in payload["detail"]
    assert "fixture health failure" in payload["detail"]
    assert "write-greeting" in payload["fields"]
    # No trial was created for a health-blocked matrix.
    assert context.store.list_trials(run_id) == []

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
        # Docker checkpoints must contain a real workspace payload, not an
        # empty fsdiff from a stub snapshot().
        for trial in ctx.store.list_trials(run.run_id):
            preview = ctx.handoff().restore_preview(run.run_id, trial.trial_id)
            assert preview["restorable"] is True, preview
            assert preview["restored_count"] >= 1, preview
            assert preview["checkpoint"]["workspace"]["kind"] == "fsdiff"
    finally:
        ctx.close()
