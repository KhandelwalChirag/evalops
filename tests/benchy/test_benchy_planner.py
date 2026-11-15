from __future__ import annotations

import pytest

from benchy.errors import CapacityImpossible, ValidationError
from benchy.planner import Planner


def test_plan_is_deterministic_and_sorted(context, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=list(reversed(bmv.task_ids)),
        trials_per_task=1,
    )
    plan = context.runs.plan(run.run_id)
    assert [t["task_id"] for t in plan.resolved_tasks] == sorted(bmv.task_ids)
    assert plan.trials == len(bmv.task_ids)
    assert plan.budget_ok
    assert plan.plan_hash
    again = Planner(context.settings, context.store).plan(
        context.store.get_run(run.run_id).spec,
        benchmark_versions={bmv.benchmark_version_id: bmv},
        manifest_hash=frozen_harness.content_hash,
    )
    assert again.plan.plan_hash == plan.plan_hash


def test_unknown_price_is_a_warning_not_zero(context, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["mystery-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
    )
    plan = context.runs.plan(run.run_id)
    assert plan.estimated_cost_usd is None
    assert any("unknown price" in w for w in plan.warnings)
    assert plan.budget_ok


def test_over_budget_plan_is_refused(context, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
        budget={"max_usd": 0.0},
    )
    plan = context.runs.plan(run.run_id)
    assert plan.budget_ok is False
    with pytest.raises(ValidationError):
        context.runs.start(run.run_id)


def test_capacity_impossible_excludes_with_numbers(context, frozen_harness, builtins, monkeypatch):
    monkeypatch.setattr(
        "benchy.planner.local_capacity",
        lambda: {"cpus": 0.5, "memory_mb": 128, "max_containers": 1},
    )
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=bmv.task_ids,
    )
    with pytest.raises(CapacityImpossible) as exc:
        context.runs.plan(run.run_id)
    assert "CPUs" in str(exc.value) or "MB" in str(exc.value)


def test_capacity_override_declares_enforced_node_capacity(monkeypatch):
    from benchy.planner import local_capacity

    monkeypatch.setenv("BENCHY_NODE_CPUS", "8")
    monkeypatch.setenv("BENCHY_NODE_MEMORY_MB", "8192")
    capacity = local_capacity()
    assert capacity["cpus"] == 8.0
    assert capacity["memory_mb"] == 8192

    # Invalid or empty overrides fall back to detection, not to a larger claim.
    monkeypatch.setenv("BENCHY_NODE_CPUS", "not-a-number")
    monkeypatch.setenv("BENCHY_NODE_MEMORY_MB", "")
    capacity = local_capacity()
    assert capacity["cpus"] >= 1.0
    assert capacity["memory_mb"] >= 1024


def test_multi_benchmark_run_executes_each_arm_on_its_own_tasks(context, frozen_harness, builtins):
    tb = builtins["terminal_bench"]
    swe = builtins["swe_lite"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[
            {"benchmark_version_id": tb.benchmark_version_id, "model_ids": ["fixture-model"]},
            {"benchmark_version_id": swe.benchmark_version_id, "model_ids": ["fixture-model"]},
        ],
        benchmark_version_id=tb.benchmark_version_id,
        task_ids=tb.task_ids + swe.task_ids,
        trials_per_task=1,
    )
    plan = context.runs.plan(run.run_id)
    assert plan.trials == len(tb.tasks) + len(swe.tasks)
    assert {item["benchmark_version_id"] for item in plan.resolved_tasks} == {
        tb.benchmark_version_id,
        swe.benchmark_version_id,
    }
    context.runs.start(run.run_id)
    context.worker.drain(timeout_s=40)
    trials = context.store.list_trials(run.run_id)
    assert len(trials) == 4
    assert {t.benchmark_version_id for t in trials} == {tb.benchmark_version_id, swe.benchmark_version_id}
    assert all(t.verdict.value == "PASS" for t in trials)
    report = context.store.get_report(run.run_id)["json"]
    assert len(report["benchmarks"]) == 2
