"""The harness's own workflow sets a budget floor.

A ceiling below that floor is a setup defect: the trial is excluded as
SETUP_BUDGET with class, reason and evidence. It is never scored as MODEL_FAIL,
never enters the scored denominator, and an unknown harness is never classified.
"""

from __future__ import annotations

import json
import types

from benchy.benchmarks import ensure_builtins
from benchy.harness_budget import derive_budget
from benchy.hashing import sha256_json
from benchy.onboarding.gates import HarnessGateRunner
from benchy.onboarding.scanner import Inventory, propose_manifest
from benchy.states import FAILURE_COUNTS_AGAINST_MODEL, FailureClass, TrialState

MINI_SOURCE = {
    "repo_url": "https://github.com/SWE-agent/mini-swe-agent",
    "commit": "a" * 40,
}
BUDGET_FIELDS = {
    "applied_steps",
    "floor_steps",
    "floor_source",
    "multiplier",
    "applied_timeout_s",
    "floor_timeout_s",
}


def _scanned_manifest(tmp_path, family="mini-swe-agent"):
    inventory = Inventory(
        root=str(tmp_path),
        harness_family=family,
        language="python",
        version="2.4.6",
    )
    return propose_manifest(inventory, dict(MINI_SOURCE))["manifest"]


def _harness(context, frozen_harness, *, family="mini-swe-agent", max_steps=4, applied_steps=None):
    """A frozen harness whose ceiling may sit below the derived floor."""
    manifest = json.loads(json.dumps(frozen_harness.manifest))
    manifest["metadata"]["harness_family"] = family
    caps = manifest["capabilities"]
    caps["max_steps"] = max_steps
    caps.pop("budget", None)
    if applied_steps is not None:
        budget = derive_budget(manifest).to_dict()
        budget["applied_steps"] = applied_steps
        caps["budget"] = budget
    record = frozen_harness.__class__(
        manifest_id=f"harn_test_{family}_{max_steps}_{applied_steps}",
        project_id=frozen_harness.project_id,
        source_id=frozen_harness.source_id,
        status=frozen_harness.status,
        name=manifest["name"],
        version=manifest["version"],
        content_hash=sha256_json(manifest),
        manifest=manifest,
        gate_report=frozen_harness.gate_report,
    )
    return context.store.save_harness(record)


def _run_with(
    context,
    harness,
    monkeypatch,
    *,
    start=True,
    benchmark="swe_lite",
    tasks=("repair-config",),
):
    """Execute one trial whose agent leaves a 0-byte patch (the vision case)."""

    def empty_patch(group, gateway, task, trial, run, model, attempt):
        # Two real model calls, then no edit at all: a 0-byte patch.
        for _ in range(2):
            context.executor._chat(gateway, model, f"BENCHY_TASK_ID={task.task_id}")

    if monkeypatch is not None:
        monkeypatch.setattr(context.executor, "_run_simulated_agent", empty_patch)
    bmv = ensure_builtins(context.store, context.settings, context.project.project_id)[
        benchmark
    ]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=harness.manifest_id,
        arms=[
            {
                "benchmark_version_id": bmv.benchmark_version_id,
                "model_ids": ["fixture-model"],
            }
        ],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=list(tasks),
        trials_per_task=1,
        budget={"max_usd": 5.0, "max_prompt_tokens": 500_000},
        concurrency={"max_trials": 1, "max_per_node": 1},
        verification={"repeats": 2},
        retries={},
        metadata={},
    )
    context.runs.plan(run.run_id)
    if start:
        context.runs.start(run.run_id)
        context.worker.drain(timeout_s=40)
    return run


def test_budget_floor_and_applied_limit_recorded_in_manifest(tmp_path):
    manifest = _scanned_manifest(tmp_path)
    budget = manifest["capabilities"]["budget"]

    assert budget["floor_steps"] == 6 > 0
    assert budget["floor_source"].startswith("mini-swe-agent prompt: six-step workflow")
    assert budget["multiplier"] == 2.0
    assert budget["applied_steps"] == 12
    assert budget["applied_steps"] >= budget["floor_steps"]
    assert budget["applied_timeout_s"] >= budget["floor_timeout_s"] > 0


def test_smoke_gate_uses_derived_floor_not_four(context, tmp_path, monkeypatch):
    manifest = _scanned_manifest(tmp_path)
    # A stale literal must not cut the smoke run below the derived floor.
    manifest["metadata"]["smoke"]["max_steps"] = 4
    commands: list[str] = []

    def exec_(command, **kwargs):
        commands.append(command)
        return types.SimpleNamespace(ok=True, exit_code=0, combined=lambda: "")

    group = types.SimpleNamespace(
        workspace=str(tmp_path),
        harness_dir=str(tmp_path),
        put_text=lambda *args: None,
        exec=exec_,
        exists=lambda path: True,
        get_text=lambda path: "ok",
    )
    gateway = types.SimpleNamespace(
        port=1,
        base_url="http://127.0.0.1:1",
        stats=types.SimpleNamespace(calls=1, errors=0),
        start=lambda: None,
        stop=lambda: None,
    )
    monkeypatch.setattr("benchy.onboarding.gates.Gateway", lambda config: gateway)
    runner = object.__new__(HarnessGateRunner)
    runner.settings = context.settings
    runner.fake_model = types.SimpleNamespace(base_url="http://127.0.0.1:1")
    runner.groups = types.SimpleNamespace(gateway_bind=lambda: ("127.0.0.1", "127.0.0.1"))

    runner._smoke(group, None, manifest)  # type: ignore[arg-type]

    assert "agent.step_limit=12" in commands[0]
    assert "agent.step_limit=4 " not in commands[0]


def test_ceiling_below_floor_is_setup_budget_not_model_fail(
    context, frozen_harness, monkeypatch
):
    harness = _harness(context, frozen_harness, max_steps=4)
    run = _run_with(context, harness, monkeypatch)
    trial = context.store.list_trials(run.run_id)[0]

    assert trial.verdict is None
    assert trial.excluded is True
    assert trial.failure_class is FailureClass.SETUP_BUDGET
    assert trial.state is TrialState.DEAD
    assert "applied_steps=4" in trial.exclude_reason
    assert "floor_steps=6" in trial.exclude_reason

    evidence = trial.verification["budget"]
    assert set(evidence) == BUDGET_FIELDS
    assert evidence["floor_source"].startswith("mini-swe-agent prompt")

    report = context.store.get_report(run.run_id)["json"]
    assert report["denominator"]["failed"] == 0
    assert report["denominator"]["excluded"] == 1
    assert report["denominator"]["scored"] == 0
    assert FAILURE_COUNTS_AGAINST_MODEL == {FailureClass.MODEL_FAIL}

    events = context.store.list_events(run.run_id, kind="trial.excluded")
    assert any(
        event.data.get("failure_class") == "SETUP_BUDGET"
        and set(event.data.get("evidence") or {}) == BUDGET_FIELDS
        for event in events
    )


def test_setup_budget_exclusion_carries_class_reason_and_evidence(
    context, frozen_harness, monkeypatch
):
    harness = _harness(context, frozen_harness, max_steps=4)
    run = _run_with(context, harness, monkeypatch)
    report = context.store.get_report(run.run_id)["json"]

    assert report["denominator"]["excluded"] == 1
    assert len(report["exclusions"]) == 1
    for row in report["exclusions"]:
        assert row["failure_class"] == FailureClass.SETUP_BUDGET.value
        assert row["reason"]
        assert set(row["evidence"]) == BUDGET_FIELDS

    row = report["trials"][0]
    assert row["failure_class"] == FailureClass.SETUP_BUDGET.value
    assert row["excluded"] is True
    assert set(row["verification"]["budget"]) == BUDGET_FIELDS


def test_unknown_harness_floor_is_not_classified(context, frozen_harness, monkeypatch):
    harness = _harness(context, frozen_harness, family="demo-harness", max_steps=4)
    assert derive_budget(harness.manifest).floor_source == "unknown"
    assert derive_budget(harness.manifest).floor_steps == 0

    run = _run_with(context, harness, monkeypatch)
    trial = context.store.list_trials(run.run_id)[0]

    assert trial.failure_class is FailureClass.MODEL_FAIL
    assert trial.excluded is False
    report = context.store.get_report(run.run_id)["json"]
    assert report["denominator"]["failed"] == 1
    assert report["denominator"]["excluded"] == 0


def test_comparability_key_changes_with_applied_step_limit(
    context, frozen_harness, tmp_path
):
    from benchy.report import build_summary
    from evalops.report.compare import compare_runs

    keys: list[str] = []
    dirs = []
    for applied in (4, 20):
        harness = _harness(context, frozen_harness, max_steps=40, applied_steps=applied)
        run = _run_with(context, harness, None, start=False)
        stored = context.store.get_run(run.run_id)
        summary = build_summary(context.store, context.settings, stored)
        keys.append(summary["run"]["comparability_key"])
        assert summary["run"]["capabilities"]["budget"]["applied_steps"] == applied
        directory = tmp_path / f"run-{applied}"
        directory.mkdir()
        (directory / "report.json").write_text(json.dumps(summary), encoding="utf-8")
        dirs.append(directory)

    assert keys[0] != keys[1]
    comparison = compare_runs(dirs[0], dirs[1])
    assert comparison.comparable is False
    assert comparison.not_comparable_reason
