from __future__ import annotations

import json

import pytest

from benchy.domain import TaskDef
from benchy.hashing import sha256_json
from benchy.states import FailureClass, RunStatus, TrialState, Verdict


def test_pass_run_has_verdicts_repeats_and_evidence(context, run_factory):
    run = run_factory()
    context.worker.drain(timeout_s=40)
    final = context.store.get_run(run.run_id)
    assert final.status is RunStatus.COMPLETED
    trials = context.store.list_trials(run.run_id)
    assert len(trials) == 2
    assert all(t.verdict is Verdict.PASS for t in trials)
    assert all(t.verification["repeats"] for t in trials)
    assert all(len(t.verification["repeats"]) == 2 for t in trials)
    assert all(t.evidence for t in trials)
    report = context.store.get_report(run.run_id)["json"]
    assert report["denominator"]["scored"] == 2
    assert report["integrity"]["all_terminal_trials_have_evidence"] is True
    assert final.recovery["bundle"]["verified"] is True


def test_injected_oom_is_retried_with_action_and_no_model_loss(context, run_factory, builtins):
    tasks = builtins["terminal_bench"].task_ids
    run = run_factory(metadata={"inject": {"oom": {"task_id": tasks[0], "attempt": 1}}})
    context.worker.drain(timeout_s=40)
    trials = {t.task_id: t for t in context.store.list_trials(run.run_id)}
    target = trials[tasks[0]]
    assert target.attempts >= 2
    assert target.verdict is Verdict.PASS
    assert target.failure_class is FailureClass.NONE
    actions = context.store.list_actions(run.run_id)
    assert any(a.type.value == "RESTART_TRIAL" for a in actions)
    report = context.store.get_report(run.run_id)["json"]
    assert report["recovery"]["restarts"] >= 1
    assert report["denominator"]["excluded"] == 0


def test_flaky_verifier_is_excluded_never_model_fail(context, run_factory, builtins):
    task = builtins["terminal_bench"].task_ids[0]
    run = run_factory(
        tasks=[task], metadata={"inject": {"verifier_flaky": [task]}}
    )
    context.worker.drain(timeout_s=40)
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.state is TrialState.DEAD
    assert trial.excluded is True
    assert trial.failure_class is FailureClass.VERIFIER_UNSTABLE
    assert trial.verdict is None
    assert trial.verification["confidence"] == "1/2 PASS"
    report = context.store.get_report(run.run_id)["json"]
    assert report["denominator"]["excluded"] == 1
    assert report["denominator"]["scored"] == 0
    assert report["integrity"]["verifier_unstable_trials"] == 1
    assert report["exclusions"][0]["failure_class"] == "VERIFIER_UNSTABLE"


def test_unknown_price_is_explicit_and_token_counts_survive(context, run_factory):
    run = run_factory(models=["mystery-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    report = context.store.get_report(run.run_id)["json"]
    assert report["cost"]["price_known"] is False
    assert report["cost"]["display"] == "unknown"
    assert report["cost"]["unknown_price_calls"] > 0
    assert report["cost"]["evaluated_usd"] == 0.0
    trial = context.store.list_trials(run.run_id)[0]
    assert trial.verdict is Verdict.PASS
    assert trial.prompt_tokens > 0
    bundle = context.store.get_run(run.run_id).recovery["bundle"]
    verification = context.evidence.verify_bundle(bundle["path"])
    assert verification.ok


def test_harness_tree_hash_uses_the_absolute_harness_path(tmp_path):
    """§1.4 surface 1: one primitive, and it hashes the *harness* tree.

    The relative form (``tree_hash("harness")``) maps to the workspace and
    hashes a different tree; the absolute form is the contract on both drivers.
    ``DEFAULT_EXCLUDES`` keeps interpreter caches from false-positiving.
    """
    from benchy.execution.base import HARNESS_TREE_PATH, LocalGroup, harness_tree_hash
    from benchy.execution.factory import harness_tree_hash as factory_harness_tree_hash

    group = LocalGroup(
        group_id="grp_harness_hash",
        run_id="run_harness_hash",
        trial_id="trial_harness_hash",
        recipe_id="rec_harness_hash",
        node_id="node_local",
        purpose="agent",
        root=tmp_path / "group",
    )
    group.harness_dir.mkdir(parents=True, exist_ok=True)
    (group.harness_dir / "harness.py").write_text("print('hi')\n", encoding="utf-8")
    (group.workspace / "harness").mkdir(parents=True, exist_ok=True)
    (group.workspace / "harness" / "decoy.py").write_text("decoy\n", encoding="utf-8")

    assert HARNESS_TREE_PATH == "/opt/benchy-harness"
    assert harness_tree_hash(group) == factory_harness_tree_hash(group)
    assert harness_tree_hash(group) != group.tree_hash("harness")

    before = harness_tree_hash(group)
    (group.harness_dir / "__pycache__").mkdir()
    (group.harness_dir / "__pycache__" / "harness.cpython-312.pyc").write_bytes(b"x")
    assert harness_tree_hash(group) == before


def test_harness_tree_mutation_is_excludable_and_never_a_model_fail():
    from benchy.states import EXCLUDABLE_FAILURES, FAILURE_COUNTS_AGAINST_MODEL

    assert FailureClass.HARNESS_TREE_MUTATED in EXCLUDABLE_FAILURES
    assert FailureClass.HARNESS_TREE_MUTATED not in FAILURE_COUNTS_AGAINST_MODEL


def test_token_cap_kills_runaway_trial(context, run_factory):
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
    events = context.store.list_events(run.run_id)
    assert any(event.kind == "budget.killed" for event in events)
    assert any(event.kind == "run.paused" for event in events)


def test_verifier_isolation_restores_gold_after_patch(context):
    task = TaskDef(
        task_id="isolation",
        benchmark_version_id="bmkv_isolation",
        instruction="enable the app",
        environment={
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "files": {"config.ini": "enabled = false\n", "verify.py": "raise SystemExit(1)\n"},
        },
        verification={"mode": "patch", "command": "python verify.py"},
        resources={"cpus": 1, "memory_mb": 256},
    )
    gold_verifier = (
        "import pathlib, sys\n"
        "p = pathlib.Path('config.ini')\n"
        "sys.exit(0 if 'enabled = true' in p.read_text() else 1)\n"
    )
    secrets = {"verifier_files": {"verify.py": gold_verifier}}
    # The agent tries to pass by replacing the verifier with a no-op. The
    # verifier group restores gold material after applying the patch, so the
    # original (unfixed) config still fails.
    patch = json.dumps(
        {
            "format": "fsdiff/1",
            "changes": {"verify.py": "import sys\nsys.exit(0)\n"},
        }
    )
    outcome = context.verifier.run(
        run_id="run_isolation",
        trial_id="trial_isolation",
        task=task,
        secrets=secrets,
        patch=patch,
        repeats=2,
    )
    assert outcome.verdict is Verdict.FAIL
    assert outcome.failure_class is FailureClass.MODEL_FAIL
    assert len(outcome.repeats) == 2


def test_guardian_records_signals_for_flaky_verifier(context, run_factory, builtins):
    task = builtins["terminal_bench"].task_ids[0]
    run = run_factory(tasks=[task], metadata={"inject": {"verifier_flaky": [task]}})
    context.worker.drain(timeout_s=40)
    final = context.store.get_run(run.run_id)
    codes = {signal["code"] for signal in final.recovery.get("guardian", [])}
    assert "VERIFIER_DISAGREEMENT" in codes
    assert "EXCLUSIONS_DISCLOSED" in codes
    assert any(event.kind == "health.gate" for event in context.store.list_events(run.run_id))
