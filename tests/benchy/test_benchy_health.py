from __future__ import annotations

import json
from pathlib import Path

from benchy.benchmarks import register_local_suite
from benchy.health import HealthService
from benchy.states import RunStatus


def _suite(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    task = {
        "task_id": "custom-check",
        "instruction": "write ok.txt containing ok",
        "environment": {
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "files": {"README.md": "custom task\n"},
        },
        "verification": {
            "mode": "artifact",
            "copy_paths": ["ok.txt"],
            "command": "python verify.py",
        },
        "resources": {"cpus": 1, "memory_mb": 256},
        "metadata": {"category": "custom"},
        "secrets": {
            "verifier_files": {
                "verify.py": (
                    "import pathlib, sys\n"
                    "p = pathlib.Path('ok.txt')\n"
                    "sys.exit(0 if p.exists() and p.read_text().strip() == 'ok' else 1)\n"
                )
            },
            "gold_files": {"ok.txt": "wrong\n"},
        },
    }
    (root / "task.json").write_text(json.dumps(task))
    return root


def test_health_gates_builtin_benchmarks(context, builtins):
    bmv = builtins["terminal_bench"]
    result = HealthService(
        settings=context.settings, store=context.store, groups=context.groups, verifier=context.verifier
    ).check_benchmark(bmv, repeats=3)
    assert result["health"] == "healthy"
    assert all(
        all(check["status"] == "pass" for check in task["checks"].values())
        for task in result["tasks"]
    )
    assert context.store.get_benchmark_version(bmv.benchmark_version_id).health == "healthy"


def test_health_detects_a_broken_gold(context, tmp_path):
    root = _suite(tmp_path / "suite")
    bmv = register_local_suite(context.store, context.project.project_id, root, name="custom-health")
    assert bmv.health == "unknown"
    result = HealthService(
        settings=context.settings, store=context.store, groups=context.groups, verifier=context.verifier
    ).check_benchmark(bmv, repeats=2)
    assert result["health"] == "broken"
    task = result["tasks"][0]
    assert task["status"] == "broken"
    assert task["checks"]["gold_passes"]["status"] == "fail"
    assert "gold" in task["detail"]


def test_broken_task_is_excluded_by_planner(context, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    context.store.save_task_health(
        bmv.benchmark_version_id,
        "write-greeting",
        "broken",
        "fixture health failure",
        {"checks": {"gold_passes": {"status": "fail"}}},
    )
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting", "add-two-numbers"],
    )
    plan = context.runs.plan(run.run_id)
    assert any(item["task_id"] == "write-greeting" and item["health"] == "broken" for item in plan.resolved_tasks)
    assert plan.trials == 1
    context.runs.start(run.run_id)
    trials = context.store.list_trials(run.run_id)
    assert [t.task_id for t in trials] == ["add-two-numbers"]
    context.worker.drain(timeout_s=30)
    assert context.store.get_run(run.run_id).status is RunStatus.COMPLETED
