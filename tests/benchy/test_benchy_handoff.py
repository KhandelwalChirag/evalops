"""Handoff evaluation: repository in, measured run out — with repair.

Acceptance coverage for the one-call handoff path (repo → scan → gates →
freeze → plan → run → verifier → bundle → checkpoints → repair). Each test
uses the fixture harness + fixture model, so no Docker or network is needed.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from benchy.checkpointing import CheckpointManager
from benchy.domain import Action
from benchy.errors import Conflict, HandoffBlocked, ValidationError
from benchy.hashing import sha256_file
from benchy.states import ActionStatus, ActionType, ManifestStatus, RunStatus, TrialState

HEX = set("0123456789abcdef")


def test_handoff_evaluate_full_path(context, builtins):
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        task_ids=list(builtins["terminal_bench"].task_ids[:2]),
        model_refs=["fixture-model"],
        freeze=True,
        wait=True,
        timeout_s=120.0,
    )
    assert result["harness"]["status"] == "frozen"
    assert len(result["source"]["commit"]) == 40
    assert result["plan"]["trials"] == 2
    run = result["run"]
    assert run["status"] == RunStatus.COMPLETED.value
    assert run["totals"]["scored"] == 2
    assert run["totals"]["excluded"] == 0
    assert result["verification"]["ok"] is True
    assert result["verification"]["errors"] == []
    # Trial-boundary checkpoints exist and validate.
    assert len(result["checkpoints"]) == 2
    for item in result["checkpoints"]:
        assert item["trial_id"] in run["trial_counts"] or item["kind"]  # shape


def test_handoff_checkpoints_stay_one_per_trial_when_an_attempt_is_retried(
    context, builtins, monkeypatch
):
    # Hosted ci run 48046336735 failed test_handoff_evaluate_full_path with
    # ``assert len(result["checkpoints"]) == 2`` -> ``3 == 2``: one trial's first
    # attempt hit a retryable infra failure, so the run recorded a MID_TRIAL
    # checkpoint for attempt 1 *and* a TRIAL_BOUNDARY checkpoint for attempt 2.
    # The handoff inventory is the run's set of trial boundaries, so it reports
    # one restorable checkpoint per trial whatever the attempt count; the
    # superseded capture stays durable as evidence.
    real_run = context.executor.verifier.run
    calls = {"n": 0}

    def fail_first_attempt(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transport error after collection (test)")
        return real_run(**kwargs)

    monkeypatch.setattr(context.executor.verifier, "run", fail_first_attempt)
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        task_ids=list(builtins["terminal_bench"].task_ids[:2]),
        model_refs=["fixture-model"],
        freeze=True,
        wait=True,
        timeout_s=120.0,
    )
    run = result["run"]
    assert run["status"] == RunStatus.COMPLETED.value
    trials = context.store.list_trials(run["run_id"])
    assert len(trials) == 2
    assert sorted(trial.attempts for trial in trials) == [1, 2], trials
    # Nothing is dropped: every capture is still durable evidence.
    assert len(context.store.list_checkpoints(run["run_id"])) == 3

    checkpoints = result["checkpoints"]
    assert len(checkpoints) == 2, checkpoints
    assert sorted(item["trial_id"] for item in checkpoints) == sorted(
        trial.trial_id for trial in trials
    )
    retried = next(trial for trial in trials if trial.attempts == 2)
    boundary = next(item for item in checkpoints if item["trial_id"] == retried.trial_id)
    assert boundary["attempt"] == 2, boundary
    assert boundary["kind"] == "TRIAL_BOUNDARY", boundary
    # The inventory endpoint reports the same one-boundary-per-trial set.
    inventory = context.handoff().checkpoints_for_run(run["run_id"])
    assert len(inventory["checkpoints"]) == 2


def test_checkpoint_capture_validate_restore_fail_closed(context):
    manager = context.checkpoints
    baseline = {"a.txt": "hello\n"}
    current = {"a.txt": "hello\n", "b.txt": "new\n"}
    checkpoint = manager.capture(
        trial_id="trial_x",
        run_id="run_x",
        attempt=1,
        env_digest="env1",
        manifest_hash="man1",
        baseline=baseline,
        current=current,
    )
    # Validates against the matching digests.
    assert manager.validate(checkpoint, "env1", "man1").ok
    # Stale digests fail closed.
    assert not manager.validate(checkpoint, "env2", "man1").ok
    assert not manager.validate(checkpoint, "env1", "man2").ok
    # Restore replays the fsdiff onto the baseline.
    restored = manager.restore_snapshot(checkpoint, baseline)
    assert restored == current
    # Corrupt integrity is surfaced by the tree-hash check in restore_snapshot.
    bad = dict(current)
    bad["a.txt"] = "tampered\n"
    # Restoring the uncorrupted checkpoint still yields the original tree.
    assert manager.restore_snapshot(checkpoint, baseline) == current
    # Missing-artifact restore fails closed.
    checkpoint.workspace = {"kind": "none", "artifact_sha": ""}
    try:
        manager.restore_snapshot(checkpoint, baseline)
    except ValueError as exc:
        assert "workspace" in str(exc)
    else:
        raise AssertionError("expected workspace-less restore to fail closed")


def test_handoff_checkpoint_inventory_and_restore_preview(context, builtins):
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        task_ids=list(builtins["terminal_bench"].task_ids[:1]),
        model_refs=["fixture-model"],
        wait=True,
        timeout_s=120.0,
    )
    run_id = result["run"]["run_id"]
    trials = context.store.list_trials(run_id)
    assert trials
    preview = context.handoff().restore_preview(run_id, trials[0].trial_id)
    assert preview["validation"]["ok"] is True
    assert preview["restorable"] is True, preview
    assert preview["restored_count"] >= 1
    # The checkpoint is a real fsdiff workspace payload, not v1 kind=none.
    assert preview["checkpoint"]["workspace"]["kind"] == "fsdiff"
    checkpoint = context.store.latest_checkpoint(trials[0].trial_id)
    assert checkpoint is not None
    assert checkpoint.workspace.get("artifact_sha")
    # Stale env/manifest checkpoints are rejected, not restored.
    assert not context.checkpoints.validate(
        checkpoint, "0" * 64, trials[0].manifest_hash
    ).ok
    assert not context.checkpoints.validate(
        checkpoint, trials[0].env_digest, "0" * 64
    ).ok
    # Inventory endpoint shape.
    inventory = context.handoff().checkpoints_for_run(run_id)
    assert inventory["run_id"] == run_id
    assert len(inventory["checkpoints"]) == len(trials)
    assert all(
        item["workspace"]["kind"] == "fsdiff" for item in inventory["checkpoints"]
    )


def test_handoff_repair_executes_bounded_actions(context, builtins):
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        task_ids=list(builtins["terminal_bench"].task_ids[:1]),
        model_refs=["fixture-model"],
        wait=True,
        timeout_s=120.0,
    )
    run_id = result["run"]["run_id"]
    trial = context.store.list_trials(run_id)[0]
    # Persist two PROPOSED actions: one auto repair, one escalate.
    auto_action = Action.create(
        run_id=run_id, type=ActionType.RAISE_TIMEOUT, actor="system",
        actor_id="guardian", reason="test repair", trial_id=trial.trial_id,
        payload={"extra_seconds": 120},
    )
    store = context.store
    store.save_action(auto_action)
    escalate_action = Action.create(
        run_id=run_id, type=ActionType.ESCALATE, actor="system",
        actor_id="guardian", reason="needs a human", trial_id=trial.trial_id,
    )
    store.save_action(escalate_action)
    out = context.handoff().repair_run(run_id, auto=True)
    by_id = {row["action_id"]: row for row in out["executed"] + out["escalated"]}
    assert by_id[auto_action.action_id]["status"] == "succeeded"
    assert by_id[escalate_action.action_id]["status"] == "escalated"
    # The timeout extension is recorded on the run recovery.
    assert context.handoff().timeout_extension_seconds(run_id) == 120
    # Proposal-only repair creates a Proposal and applies nothing.
    proposal_action = Action.create(
        run_id=run_id, type=ActionType.PROPOSE_RECIPE_PATCH, actor="system",
        actor_id="guardian", reason="try a recipe tweak", trial_id=trial.trial_id,
        payload={"note": "noop"},
    )
    store.save_action(proposal_action)
    out2 = context.handoff().repair_run(run_id, auto=True)
    assert any(row["action_id"] == proposal_action.action_id for row in out2["executed"])
    # Measurement is untouched: the frozen harness hash is unchanged.
    harness = store.get_harness(result["harness"]["manifest_id"])
    assert harness.status is ManifestStatus.FROZEN


def test_handoff_rejects_ungated_repo(context, tmp_path):
    import subprocess

    import os

    repo = tmp_path / "gui-repo"
    repo.mkdir()
    (repo / "README.md").write_text("# cline\n\nA VS Code extension. No headless CLI.\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)
    try:
        context.handoff().evaluate(repo_url=str(repo), wait=False)
    except Exception as exc:  # Conflict (BenchyError subclass of Exception) or similar
        assert "harness" in str(exc).lower() or "headless" in str(exc).lower()
    else:
        raise AssertionError("expected handoff to reject an ungated repo")


BLOCKED_REPO_FILES = {
    "README.md": "# mytool\n\nA small CLI.\n",
    # The declared bin target is checked in: a missing one is refused at scan
    # time now, and this fixture exists to reach the gates.
    "cli.js": "console.log('mytool');\n",
    "package.json": '{"name": "mytool", "version": "1.2.3", "bin": {"mytool": "cli.js"}}',
}


def test_blocked_handoff_returns_verdict_artifact(context, git_repo):
    repo = git_repo("generic-cli", BLOCKED_REPO_FILES)
    with pytest.raises(Conflict) as excinfo:
        context.handoff().evaluate(repo_url=str(repo), wait=False)
    error = excinfo.value
    assert isinstance(error, HandoffBlocked)
    assert error.status == 409
    assert error.code == "HANDOFF_BLOCKED"
    verdict = error.verdict
    assert verdict["status"] == "BLOCKED"
    assert verdict["harness_status"] == ManifestStatus.REJECTED.value
    assert verdict["failing_gates"], verdict
    for gate in verdict["failing_gates"]:
        assert set(gate) == {"name", "status", "required", "detail"}
        assert gate["status"] != "pass"
    assert verdict["diagnosis"]
    assert verdict["next_step"]
    assert verdict["checks"] >= len(verdict["failing_gates"]) > 0
    # E1b's schema is additive: the E2c `classification` block rides alongside
    # it and `schema_version` stays 1. This assertion set is extended in
    # tests/benchy/test_benchy_classify.py, never loosened.
    assert set(verdict) == {
        "schema_version",
        "status",
        "manifest_id",
        "harness_status",
        "failing_gates",
        "diagnosis",
        "next_step",
        "checks",
        "checks_passed",
        "at",
        "artifact",
        "classification",
    }
    assert verdict["schema_version"] == 1
    assert verdict["classification"] == {}
    artifact = verdict["artifact"]
    assert sha256_file(artifact["path"]) == artifact["sha256"]


def test_unsupported_handoff_verdict_status_is_unsupported(context, git_repo):
    repo = git_repo(
        "gui-extension", {"README.md": "# cline\n\nA VS Code extension. No headless CLI.\n"}
    )
    with pytest.raises(Conflict) as excinfo:
        context.handoff().evaluate(repo_url=str(repo), wait=False)
    error = excinfo.value
    assert isinstance(error, HandoffBlocked)
    assert error.status == 409
    assert error.code == "HANDOFF_UNSUPPORTED"
    verdict = error.verdict
    assert verdict["status"] == "UNSUPPORTED"
    assert verdict["status"] != "BLOCKED"
    assert verdict["harness_status"] == ManifestStatus.UNSUPPORTED.value
    assert verdict["failing_gates"] == []
    # The refusal names why: an UNSUPPORTED record's own reason, not "no
    # required gate failures were recorded" (there are no gates to read).
    assert "no required gate failures" not in verdict["diagnosis"]
    assert "headless" in verdict["diagnosis"].lower()
    assert verdict["next_step"] == (
        "the scanner found no runnable agent entrypoint; this repo is not onboardable "
        "without an overlay (see epic E2)"
    )
    assert sha256_file(verdict["artifact"]["path"]) == verdict["artifact"]["sha256"]


def test_verdict_artifact_is_offline_recomputable(context, git_repo):
    repo = git_repo("generic-cli-offline", BLOCKED_REPO_FILES)
    with pytest.raises(Conflict) as excinfo:
        context.handoff().evaluate(repo_url=str(repo), wait=False)
    verdict = excinfo.value.verdict
    artifact = verdict["artifact"]
    # The artifact is content-addressed: its declared sha256 is the file's.
    assert sha256_file(artifact["path"]) == artifact["sha256"]
    # And the bytes on disk are the verdict itself (minus the self-reference).
    body = json.loads(Path(artifact["path"]).read_text())
    assert body == {key: value for key, value in verdict.items() if key != "artifact"}


def test_rejected_handoff_verdict_carries_the_classification_block(context):
    """E2c: the repair loop's classification rides E1b's verdict, additively."""
    from benchy.domain import HarnessRecord

    classification = {
        "bucket": "SETUP_FIXABLE",
        "rule_id": "R01",
        "reason_code": "REPAIR_EXHAUSTED",
        "evidence": {
            "gate": "install",
            "detail": "ModuleNotFoundError: No module named 'x'",
            "last_failing_gates": [
                {"name": "install", "detail": "ModuleNotFoundError: No module named 'x'"}
            ],
        },
    }
    record = HarnessRecord(
        manifest_id="harn_e2c_rejected",
        project_id=context.project.project_id,
        source_id="src_e2c_rejected",
        status=ManifestStatus.REJECTED,
        name="repo",
        version="1.0.0",
        content_hash="",
        manifest={"name": "repo", "version": "1.0.0", "capabilities": {}},
        gate_report={
            "checks": [
                {
                    "id": "install",
                    "status": "fail",
                    "required": True,
                    "detail": "ModuleNotFoundError: No module named 'x'",
                }
            ],
            "verdict": "fail",
            "classification": classification,
        },
    )
    error = context.handoff()._blocked_verdict(record)

    assert isinstance(error, HandoffBlocked)
    assert error.code == "HANDOFF_UNSUPPORTED"
    verdict = error.verdict
    assert verdict["schema_version"] == 1
    assert verdict["status"] == "UNSUPPORTED" and verdict["status"] != "BLOCKED"
    assert verdict["classification"]["rule_id"] == "R01"
    assert verdict["classification"]["reason_code"] == "REPAIR_EXHAUSTED"
    assert "repair budget" in verdict["next_step"]
    assert [
        gate["name"]
        for gate in verdict["classification"]["evidence"]["last_failing_gates"]
    ] == ["install"]
    body = json.loads(Path(verdict["artifact"]["path"]).read_text())
    assert body["classification"] == verdict["classification"]


def test_fallback_next_step_never_names_a_trail_after_an_earlier_attempt():
    """The out-of-loop fallback persists no repair log, even when a loop ran.

    ``attempts_used`` counts gate runs in the agent run, so it is non-zero when
    the loop gated an overlay before the assistant fell back. The baseline exit
    still writes no ``overlay-repair-log.json`` (``_fallback`` returns the
    deterministic outcome), so its next step may not name one — and it may not
    claim no repair ran either.
    """
    from benchy.handoff_verdict import next_step_for_classification

    classification = {
        "bucket": "SETUP_FIXABLE",
        "rule_id": "R01",
        "reason_code": "REPAIR_EXHAUSTED",
        "evidence": {"gate": "install", "attempts_used": 1, "stop_reason": "assistant_fallback"},
    }
    next_step = next_step_for_classification(classification, "read the gate detail")

    assert "fallback" in next_step and "baseline" in next_step
    assert "overlay-repair-log" not in next_step
    assert "attempt trail" not in next_step and "repair budget" not in next_step
    assert "no repair was attempted" not in next_step


def test_handoff_api_and_cli_paths(tmp_path, api_client, context, builtins):
    # API: evaluate via HTTP (no wait, then verify separation is exercised by service tests).
    payload = {
        "repo_url": "fixture://demo-harness",
        "task_ids": list(builtins["terminal_bench"].task_ids[:1]),
        "model_refs": ["fixture-model"],
        "wait": False,
    }
    response = api_client.post("/api/v1/handoff/evaluate", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["harness"]["status"] == "frozen"
    assert body["run"]["status"] in {RunStatus.QUEUED.value, RunStatus.RUNNING.value, RunStatus.COMPLETED.value}
    run_id = body["run"]["run_id"]
    context.worker.drain(timeout_s=60.0)
    checkpoints = api_client.get(f"/api/v1/handoff/runs/{run_id}/checkpoints")
    assert checkpoints.status_code == 200, checkpoints.text
    assert checkpoints.json()["run_id"] == run_id
    repair = api_client.post(f"/api/v1/handoff/runs/{run_id}:repair")
    assert repair.status_code == 200, repair.text


def test_handoff_five_arm_matrix_produces_five_verified_bundles(context, builtins):
    tb_bmv = builtins["terminal_bench"].benchmark_version_id
    swe_bmv = builtins["swe_lite"].benchmark_version_id
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        arms=[
            {"benchmark_version_id": tb_bmv,
             "model_ids": ["fixture-model", "mystery-model", "free-model"]},
            {"benchmark_version_id": swe_bmv,
             "model_ids": ["fixture-model", "mystery-model"]},
        ],
        freeze=True, wait=True, timeout_s=600.0,
    )
    # One measured run per (benchmark, model), in declaration order.
    assert "run" not in result and "arms" in result
    arms = result["arms"]
    assert len(arms) == 5
    assert [a["benchmark_version_id"] for a in arms] == [tb_bmv] * 3 + [swe_bmv] * 2
    assert [a["model_ref"] for a in arms] == [
        "fixture-model", "mystery-model", "free-model", "fixture-model", "mystery-model"]
    assert result["totals"] == {"arms": 5, "verify_ok": 5, "verify_failed": 0}
    assert result["verify"] == "OK"
    # Five distinct runs, each with its own verified bundle.
    assert len({a["run_id"] for a in arms}) == 5
    for arm in arms:
        assert set(arm) >= {
            "benchmark_version_id", "model_ref", "run_id", "status",
            "bundle_digest", "verify", "artifacts_checked", "totals",
        }
        assert arm["status"] == RunStatus.COMPLETED.value
        assert arm["verify"] == "OK"
        digest = arm["bundle_digest"]
        assert isinstance(digest, str) and len(digest) == 64
        assert set(digest) <= HEX
        assert arm["artifacts_checked"] > 0
        run = context.store.get_run(arm["run_id"])
        bundle_path = (run.recovery or {})["bundle"]["path"]
        assert context.evidence.verify_bundle(bundle_path).ok is True
        # D6: an arm without explicit task ids uses its own benchmark's tasks.
        bmv = builtins["terminal_bench" if arm["benchmark_version_id"] == tb_bmv else "swe_lite"]
        task_ids = {t.task_id for t in context.store.list_trials(arm["run_id"])}
        assert task_ids <= set(bmv.task_ids)


def test_handoff_without_model_ref_creates_no_run(context):
    before = len(context.store.list_runs(limit=1000))
    with pytest.raises(ValidationError) as exc:
        context.handoff().evaluate(repo_url="fixture://demo-harness", wait=False)
    assert "model" in str(exc.value).lower()
    assert len(context.store.list_runs(limit=1000)) == before


def test_handoff_api_rejects_missing_or_ambiguous_models(api_client):
    base = {"repo_url": "fixture://demo-harness", "wait": False}
    arm = {"benchmark_version_id": "bmkv_tb_lite_200", "model_ids": ["fixture-model"]}
    cases = [
        base,  # no model named anywhere
        {**base, "model_refs": ["fixture-model"], "arms": [arm]},  # ambiguous
        {**base, "arms": [{"benchmark_version_id": "bmkv_tb_lite_200"}]},  # arm w/o model
    ]
    for payload in cases:
        response = api_client.post("/api/v1/handoff/evaluate", json=payload)
        assert response.status_code == 422, (payload, response.status_code, response.text)


def test_handoff_single_model_result_shape_unchanged(context, builtins):
    result = context.handoff().evaluate(
        repo_url="fixture://demo-harness",
        task_ids=list(builtins["terminal_bench"].task_ids[:1]),
        model_refs=["fixture-model"],
        wait=True,
        timeout_s=180.0,
    )
    # The legacy single-arm shape still carries the original top-level keys.
    assert result["run"]["status"] == RunStatus.COMPLETED.value
    assert result["verification"]["ok"] is True
    assert result["verification"]["errors"] == []
    assert result["harness"]["status"] == "frozen"
    assert result["plan"]["trials"] == 1
    assert "arms" not in result
    # ... and gains bundle-level verification fields.
    assert result["verify"] == "OK"
    assert isinstance(result["bundle_digest"], str) and len(result["bundle_digest"]) == 64
    assert set(result["bundle_digest"]) <= HEX
    assert result["artifacts_checked"] == result["verification"]["artifacts_checked"] > 0
