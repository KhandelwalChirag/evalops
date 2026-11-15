from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchy.benchmarks import register_local_suite, register_terminal_bench
from benchy.config import Settings
from benchy.context import AppContext
from benchy.execution.factory import docker_available
from benchy.domain import TaskDef
from benchy.health import HealthService
from benchy.states import RunStatus
from benchy.verification import (
    EMPTY_TREE_HASH,
    collect_task_artifacts,
    decode_secret_file,
    secret_files,
)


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


class _ArtifactGroup:
    """Minimal group: file tree plus copy_out with provider-shaped paths."""

    def __init__(self, files: dict[str, str]):
        self.files = files

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        import pathlib

        root = pathlib.Path(host_dir)
        prefix = path.strip("/")
        copied: list[str] = []
        for key, content in sorted(self.files.items()):
            if key != prefix and not key.startswith(prefix.rstrip("/") + "/"):
                continue
            target = root / key
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
            copied.append(key)
        return copied


def test_artifact_mapping_excludes_match_declared_source(tmp_path):
    """vpp-loss-divergence declares {source, exclude}; copying its dict as a
    path produced a literal ``/workspace/{'source': ...}`` and failed gold.

    The source path is preserved for the verifier and exclusion globs are
    applied relative to that source (not to the staging root).
    """
    task = TaskDef(
        task_id="mapped-artifacts",
        benchmark_version_id="bmv",
        instruction="fix it",
        environment={"base_image": "python:3.12-slim", "workdir": "/app"},
        verification={
            "mode": "artifact",
            "copy_paths": [],
            "artifact_specs": [
                {
                    "source": "/srv/pkg",
                    "exclude": ["*.pyc", "__pycache__", "skip.py"],
                }
            ],
        },
        resources={"cpus": 1, "memory_mb": 256},
    )
    group = _ArtifactGroup(
        {
            "srv/pkg/keep.py": "KEEP = 1\n",
            "srv/pkg/skip.py": "SKIP = 1\n",
            "srv/pkg/__pycache__/keep.cpython-312.pyc": "binary-ish",
            "app/unrelated.py": "NO = 1\n",
        }
    )

    artifacts, missing = collect_task_artifacts(group, task, tmp_path / "staging")

    assert missing == []
    assert artifacts == {"/srv/pkg/keep.py": "KEEP = 1\n"}


def test_service_artifacts_are_reported_as_unsupported(tmp_path):
    task = TaskDef(
        task_id="multi-container",
        benchmark_version_id="bmv",
        instruction="fix it",
        environment={"base_image": "python:3.12-slim", "workdir": "/app"},
        verification={
            "mode": "artifact",
            "copy_paths": [],
            "artifact_specs": [
                {"source": "/tmp/kafka.tgz", "service": "kafka", "exclude": []}
            ],
        },
        resources={"cpus": 1, "memory_mb": 256},
    )

    artifacts, missing = collect_task_artifacts(_ArtifactGroup({}), task, tmp_path)

    assert artifacts == {}
    assert missing and "multi-container" in missing[0]


def test_binary_gold_secret_roundtrip():
    payload = b"\x89PNG\r\n\x1a\n\x00\xff"
    encoded = {"encoding": "base64", "data": __import__("base64").b64encode(payload).decode()}

    assert decode_secret_file(encoded) == payload
    assert secret_files({"/solution/x.png": encoded})["/solution/x.png"] == payload


def test_registration_rejects_multi_container_artifacts(context, tmp_path):
    """A compose-service artifact cannot be collected by a single container.

    Refuse at registration with the exact reason instead of registering a
    benchmark that can never pass health (payments-pipeline-fix).
    """
    d = tmp_path / "tb-service-artifact"
    (d / "environment").mkdir(parents=True)
    (d / "tests").mkdir()
    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /app\n", encoding="utf-8"
    )
    (d / "tests" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nCOPY . /tests/\n", encoding="utf-8"
    )
    (d / "instruction.md").write_text("Do the thing.\n", encoding="utf-8")
    (d / "task.toml").write_text(
        'schema_version = "1.0"\n'
        'artifacts = [{ source = "/tmp/kafka.tgz", service = "kafka" }]\n'
        '[task]\nname = "fixture/service-artifact"\nversion = "1.0.0"\n'
        '[verifier]\ntimeout_sec = 60.0\nenvironment_mode = "separate"\n'
        '[environment]\ncpus = 1\nmemory_mb = 512\n',
        encoding="utf-8",
    )

    with pytest.raises(NotImplementedError, match="multi-container"):
        register_terminal_bench(
            context.store,
            context.project.project_id,
            [d],
            name="service-artifact",
            version="1.0.0",
            build_images=False,
        )
