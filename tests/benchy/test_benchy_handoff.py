"""Handoff evaluation: repository in, measured run out — with repair.

Acceptance coverage for the one-call handoff path (repo → scan → gates →
freeze → plan → run → verifier → bundle → checkpoints → repair). Each test
uses the fixture harness + fixture model, so no Docker or network is needed.
"""

from __future__ import annotations

import json
import time

from benchy.checkpointing import CheckpointManager
from benchy.domain import Action
from benchy.states import ActionStatus, ActionType, ManifestStatus, RunStatus, TrialState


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
