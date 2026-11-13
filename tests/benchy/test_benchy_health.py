from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchy.benchmarks import register_local_suite, register_terminal_bench
from benchy.config import Settings
from benchy.context import AppContext
from benchy.execution.factory import docker_available
from benchy.health import HealthService
from benchy.states import RunStatus
from benchy.verification import EMPTY_TREE_HASH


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


def test_env_digest_uses_task_environment_not_an_empty_workspace(context, builtins):
    service = HealthService(
        settings=context.settings,
        store=context.store,
        groups=context.groups,
        verifier=context.verifier,
    )
    task = builtins["terminal_bench"].tasks[0]

    digest = service._env_digest(task)

    assert digest
    assert digest != EMPTY_TREE_HASH
    assert len(digest) == 64


def test_health_fails_when_the_environment_dockerfile_is_missing(context, tmp_path):
    root = tmp_path / "missing-dockerfile-suite"
    root.mkdir()
    missing_env = root / "environment"
    task = {
        "task_id": "missing-dockerfile",
        "instruction": "do it",
        "environment": {
            "base_image": "python:3.12-slim",
            "workdir": "/app",
            "files": {"README.md": "x"},
        },
        "verification": {
            "mode": "artifact",
            "copy_paths": ["/app/out.txt"],
            "command": "true",
            "agent": {
                "build_context": str(missing_env),
                "dockerfile": str(missing_env / "Dockerfile"),
                "image_tag": "fixture-missing",
            },
        },
        "resources": {"cpus": 1, "memory_mb": 256},
        "secrets": {"gold_files": {"/solution/solve.sh": "echo hi\n"}},
    }
    (root / "task.json").write_text(json.dumps(task))
    bmv = register_local_suite(
        context.store, context.project.project_id, root, name="missing-dockerfile-suite"
    )

    result = HealthService(
        settings=context.settings,
        store=context.store,
        groups=context.groups,
        verifier=context.verifier,
    ).check_benchmark(bmv, repeats=1)

    assert result["health"] == "broken"
    check = result["tasks"][0]["checks"]["reproducible_env"]
    assert check["status"] == "fail"
    assert "Dockerfile" in check["detail"]


def _docker_tb_fixture(root: Path, *, with_gold: bool = True) -> Path:
    d = root / ("tb-gold" if with_gold else "tb-no-gold")
    (d / "environment" / "app").mkdir(parents=True)
    (d / "tests").mkdir()
    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /app\nCOPY app/ /app/\n", encoding="utf-8"
    )
    (d / "environment" / "app" / "placeholder.txt").write_text("base\n", encoding="utf-8")
    (d / "tests" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /tests\nCOPY . /tests/\nRUN mkdir -p /app\n",
        encoding="utf-8",
    )
    (d / "tests" / "test.sh").write_text(
        "#!/bin/bash\n"
        "set -e\n"
        "mkdir -p /logs/verifier\n"
        "if [ -f /app/out.txt ] && [ \"$(cat /app/out.txt)\" = \"ok\" ]; then\n"
        "  echo 1 > /logs/verifier/reward.txt\n"
        "else\n"
        "  echo 0 > /logs/verifier/reward.txt\n"
        "fi\n",
        encoding="utf-8",
    )
    (d / "instruction.md").write_text("Write ok to /app/out.txt.\n", encoding="utf-8")
    (d / "task.toml").write_text(
        'schema_version = "2.0"\n'
        'artifacts = ["/app/out.txt"]\n'
        '[task]\nname = "fixture/tb-health"\nversion = "2.3.0"\n'
        '[verifier]\ntimeout_sec = 60.0\nenvironment_mode = "separate"\n'
        '[agent]\ntimeout_sec = 120.0\n'
        '[environment]\ncpus = 1\nmemory_mb = 512\nstorage_mb = 1024\n',
        encoding="utf-8",
    )
    if with_gold:
        (d / "solution").mkdir()
        (d / "solution" / "solve.sh").write_text(
            "#!/bin/bash\necho ok > /app/out.txt\n", encoding="utf-8"
        )
    return d


@pytest.mark.skipif(not docker_available(), reason="Docker is required for TB health")
def test_terminal_bench_fixture_health_with_docker(tmp_path):
    settings = Settings.load(tmp_path / "home")
    settings.runtime = "docker"
    settings.auto_worker = False
    settings.worker_poll_s = 0.02
    context = AppContext.create(settings, runtime="docker", start_worker=False)
    try:
        healthy = register_terminal_bench(
            context.store,
            context.project.project_id,
            [_docker_tb_fixture(tmp_path)],
            name="tb-health-fixture",
            version="2.3.0",
        )
        broken = register_terminal_bench(
            context.store,
            context.project.project_id,
            [_docker_tb_fixture(tmp_path, with_gold=False)],
            name="tb-missing-gold-fixture",
            version="2.3.0",
        )
        service = HealthService(
            settings=context.settings,
            store=context.store,
            groups=context.groups,
            verifier=context.verifier,
        )

        healthy_result = service.check_benchmark(healthy, repeats=1)
        assert healthy_result["health"] == "healthy", healthy_result
        assert healthy_result["tasks"][0]["checks"]["gold_passes"]["status"] == "pass"
        assert (
            healthy_result["tasks"][0]["checks"]["untouched_env_fails"]["status"]
            == "pass"
        )

        broken_result = service.check_benchmark(broken, repeats=1)
        assert broken_result["health"] == "broken"
        assert broken_result["tasks"][0]["checks"]["gold_passes"]["status"] == "fail"
    finally:
        context.close()
