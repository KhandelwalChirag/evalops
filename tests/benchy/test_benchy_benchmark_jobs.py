"""Async benchmark registration/health, license propagation, and image policy.

These tests exercise the real registration and health paths. The only injected
piece is the Docker image builder, which is deliberately slow so the job's
honest per-image progress is observable without building an image.
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchy import verification
from benchy.benchmark_jobs import BenchmarkJobService
from benchy.benchmarks import register_terminal_bench
from benchy.verification import (
    build_image,
    image_reference,
    validate_image_policy,
)

WEB = Path(__file__).resolve().parents[2] / "benchy" / "web"


def _tb_task_dir(root: Path, task_id: str, *, license: str = "MIT") -> Path:
    d = root / task_id
    (d / "environment" / "app").mkdir(parents=True)
    (d / "tests").mkdir()
    (d / "solution").mkdir()
    (d / "environment" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nWORKDIR /srv/app\nCOPY app/ /srv/app/\n",
        encoding="utf-8",
    )
    (d / "environment" / "app" / "main.py").write_text("VALUE = 0\n", encoding="utf-8")
    (d / "tests" / "Dockerfile").write_text(
        "FROM python:3.12-slim\nCOPY . /tests/\nRUN mkdir -p /srv/app\n",
        encoding="utf-8",
    )
    (d / "tests" / "test.sh").write_text(
        "#!/bin/bash\nmkdir -p /logs/verifier\necho 1 > /logs/verifier/reward.txt\n",
        encoding="utf-8",
    )
    (d / "instruction.md").write_text("Repair the thing.\n", encoding="utf-8")
    license_line = f'license = "{license}"\n' if license else ""
    (d / "task.toml").write_text(
        'schema_version = "2.0"\n'
        'artifacts = ["/srv/app/out.txt"]\n'
        '[task]\nname = "fixture/task"\nversion = "2.0.0"\n'
        '[verifier]\ntimeout_sec = 45.0\nenvironment_mode = "separate"\n'
        '[agent]\ntimeout_sec = 120.0\n'
        '[environment]\ncpus = 1\nmemory_mb = 512\nstorage_mb = 1024\n'
        "[metadata]\n"
        f"{license_line}"
        'category = "test"\n',
        encoding="utf-8",
    )
    (d / "solution" / "solve.sh").write_text(
        "#!/usr/bin/env bash\necho solved > /srv/app/out.txt\n", encoding="utf-8"
    )
    return d


def _local_suite(root: Path, *, count: int = 12, broken: int = -1) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    verifier = (
        "import pathlib, sys\n"
        "p = pathlib.Path('out.txt')\n"
        "if not p.exists() or p.read_text().strip() != 'ok':\n"
        "    print('FAIL: out.txt is not ok')\n"
        "    sys.exit(1)\n"
        "print('PASS')\n"
    )
    for index in range(count):
        task_id = f"task-{index:02d}"
        task = {
            "task_id": task_id,
            "instruction": f"write ok for {task_id}",
            "environment": {
                "base_image": "python:3.12-slim",
                "workdir": "/workspace",
                "files": {"README.md": f"# {task_id}\n"},
            },
            "verification": {
                "mode": "artifact",
                "copy_paths": ["out.txt"],
                "command": "python verify.py",
            },
            "resources": {"cpus": 1, "memory_mb": 256},
            "metadata": {"category": "test"},
            "secrets": {
                "verifier_files": {"verify.py": verifier},
                "gold_files": {"out.txt": "wrong\n" if index == broken else "ok\n"},
            },
        }
        (root / f"{task_id}.json").write_text(json.dumps(task), encoding="utf-8")
    return root


def _job_service(context, **kwargs) -> BenchmarkJobService:
    return BenchmarkJobService(
        settings=context.settings,
        store=context.store,
        groups=context.groups,
        verifier=context.verifier,
        **kwargs,
    )


def _wait(service: BenchmarkJobService, job_id: str, timeout_s: float = 60.0) -> dict:
    job = service.wait(job_id, timeout_s=timeout_s)
    assert job["terminal"], job
    return job


@pytest.mark.parametrize("license_value", ["Apache-2.0", "MIT"])
def test_terminal_bench_license_propagates_from_task_metadata(
    context, tmp_path, license_value
):
    """Regression for the literal ``check-benchmark-license`` placeholder."""
    task_dir = _tb_task_dir(tmp_path, "licensed-task", license=license_value)

    bmv = register_terminal_bench(
        context.store,
        context.project.project_id,
        [task_dir],
        name=f"tb-license-{license_value.lower()}",
        build_images=False,
    )

    benchmark = context.store.get_benchmark(bmv.benchmark_id)
    assert benchmark.license == license_value
    assert benchmark.license != "check-benchmark-license"
    assert bmv.provenance["license"] == license_value
    assert bmv.provenance["license_source"] == "task.toml metadata"
    assert bmv.provenance["task_licenses"] == {"licensed-task": license_value}


def test_terminal_bench_missing_license_is_unknown_not_a_placeholder(context, tmp_path):
    task_dir = _tb_task_dir(tmp_path, "unlicensed-task", license="")

    bmv = register_terminal_bench(
        context.store,
        context.project.project_id,
        [task_dir],
        name="tb-unlicensed",
        build_images=False,
    )

    assert context.store.get_benchmark(bmv.benchmark_id).license == "unknown"
    assert bmv.provenance["license_source"] == "not declared"


def test_terminal_bench_mixed_and_missing_licenses_are_disclosed(context, tmp_path):
    mit = _tb_task_dir(tmp_path, "mit-task", license="MIT")
    apache = _tb_task_dir(tmp_path / "other", "apache-task", license="Apache-2.0")
    missing = _tb_task_dir(tmp_path / "third", "missing-task", license="")

    bmv = register_terminal_bench(
        context.store,
        context.project.project_id,
        [mit, apache, missing],
        name="tb-mixed-license",
        build_images=False,
    )

    benchmark = context.store.get_benchmark(bmv.benchmark_id)
    assert benchmark.license == "multiple: Apache-2.0, MIT, unknown"
    assert bmv.provenance["license_source"] == "task.toml metadata (mixed)"
    assert bmv.provenance["task_licenses"] == {
        "apache-task": "Apache-2.0",
        "missing-task": "",
        "mit-task": "MIT",
    }


def test_terminal_bench_explicit_license_override_wins(context, tmp_path):
    task_dir = _tb_task_dir(tmp_path, "override-task", license="MIT")

    bmv = register_terminal_bench(
        context.store,
        context.project.project_id,
        [task_dir],
        name="tb-override",
        build_images=False,
        license="Proprietary",
    )

    assert context.store.get_benchmark(bmv.benchmark_id).license == "Proprietary"
    assert bmv.provenance["license_source"] == "explicit"


def test_async_registration_with_twelve_tasks_reports_slow_build_progress(
    context, tmp_path
):
    task_dirs = [
        _tb_task_dir(tmp_path, f"slow-task-{index:02d}", license="MIT")
        for index in range(12)
    ]
    build_calls: list[str] = []

    def slow_builder(**kwargs) -> str:
        # Deliberately slow, injectable build path. The test asserts this
        # actually ran 24 times (agent + verifier per task), not that a fake
        # "healthy" result was produced.
        time.sleep(0.02)
        tag = str(kwargs["image_tag"])
        build_calls.append(tag)
        return tag

    service = _job_service(context, image_builder=slow_builder)
    started = time.monotonic()
    started_job = service.start_registration(
        project_id=context.project.project_id,
        name="tb-slow-12",
        terminal_bench=True,
        task_dirs=[str(path) for path in task_dirs],
        version="2.1.0",
        build_images=True,
        image_cache="rebuild",
        image_visibility="private",
        image_namespace="benchy-test",
    )
    job = _wait(service, started_job["job_id"], timeout_s=60)
    elapsed = time.monotonic() - started

    assert job["status"] == "succeeded", job
    assert job["result"]["task_count"] == 12
    assert job["result"]["license"] == "MIT"
    assert len(build_calls) == 24
    assert elapsed >= 0.4, "the slow injectable build path was not exercised"

    bmv = context.store.get_benchmark_version(job["result"]["benchmark_version_id"])
    assert len(bmv.tasks) == 12
    for task in bmv.tasks:
        assert task.metadata["build"]["cache"] == "rebuild"
        assert task.metadata["build"]["visibility"] == "private"
        assert task.verification["agent"]["image_tag"].startswith(
            "benchy-test/evalops-tb-"
        )

    events = context.store.list_events(job["job_id"])
    progress = [
        event.data
        for event in events
        if event.kind == "benchmark.job.progress"
        and event.data.get("progress", {}).get("images_total")
    ]
    images_done = [int(event["progress"]["images_done"]) for event in progress]
    assert images_done == sorted(images_done)
    assert max(images_done) == 24
    assert any(event.get("task_id") == "slow-task-00" for event in progress)
    assert progress[-1]["progress"]["percent"] == 100


def test_async_health_with_twelve_tasks_keeps_a_broken_task_visible(context, tmp_path):
    suite = _local_suite(tmp_path / "suite-12", count=12, broken=7)
    service = _job_service(context)

    registration = _wait(
        service,
        service.start_registration(
            project_id=context.project.project_id,
            name="local-health-12",
            source=str(suite),
            version="1.0.0",
        )["job_id"],
    )
    assert registration["status"] == "succeeded", registration
    bmv_id = registration["result"]["benchmark_version_id"]

    job = _wait(
        service,
        service.start_health(
            project_id=context.project.project_id,
            benchmark_version_id=bmv_id,
            repeats=1,
        )["job_id"],
        timeout_s=120,
    )

    assert job["status"] == "succeeded", job
    result = job["result"]
    assert result["health"] == "broken"
    assert result["broken"] == ["task-07"]
    assert len(result["tasks"]) == 12
    broken = next(task for task in result["tasks"] if task["task_id"] == "task-07")
    assert broken["status"] == "broken"
    assert broken["checks"]["gold_passes"]["status"] == "fail"
    healthy = [task for task in result["tasks"] if task["task_id"] != "task-07"]
    assert all(task["status"] == "healthy" for task in healthy), healthy

    stored = context.store.task_health(bmv_id)
    assert stored["task-07"]["status"] == "broken"
    assert stored["task-00"]["status"] == "healthy"
    assert context.store.get_benchmark_version(bmv_id).health == "broken"

    events = context.store.list_events(job["job_id"])
    task_events = [
        event.data
        for event in events
        if event.kind == "benchmark.job.progress" and event.data.get("task_status")
    ]
    assert len(task_events) == 12
    assert any(
        event.get("task_id") == "task-07" and event.get("task_status") == "broken"
        for event in task_events
    )


def test_build_image_reuses_a_local_image_and_rebuild_is_explicit(
    monkeypatch, tmp_path
):
    context = tmp_path / "context"
    context.mkdir()
    dockerfile = context / "Dockerfile"
    dockerfile.write_text("FROM python:3.12-slim\n", encoding="utf-8")

    docker_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr("benchy.execution.factory.docker_available", lambda: True)
    monkeypatch.setattr(verification, "docker_image_exists", lambda tag: True)
    monkeypatch.setattr(
        verification,
        "_docker",
        lambda *args, **kwargs: (
            docker_calls.append(tuple(args))
            or SimpleNamespace(returncode=0, stdout="", stderr="")
        ),
    )

    tag = "benchy-task-reuse-test"
    assert (
        build_image(
            build_context=context,
            dockerfile=dockerfile,
            image_tag=tag,
            cache="reuse",
        )
        == tag
    )
    assert docker_calls == []

    assert (
        build_image(
            build_context=context,
            dockerfile=dockerfile,
            image_tag=tag,
            cache="rebuild",
            visibility="private",
            labels={"benchy.visibility": "private"},
        )
        == tag
    )
    assert docker_calls, "rebuild must invoke docker build"
    args = docker_calls[-1]
    assert "--no-cache" in args
    assert "--label" in args
    assert "benchy.visibility=private" in args


def test_image_policy_is_validated_and_private_tags_are_local():
    assert validate_image_policy("reuse", "local", "") == ("reuse", "local", "")
    assert validate_image_policy("rebuild", "private", "team/images") == (
        "rebuild",
        "private",
        "team/images",
    )
    assert image_reference("evalops-tb-abc", visibility="local") == "evalops-tb-abc"
    assert (
        image_reference("evalops-tb-abc", visibility="private", namespace="team")
        == "team/evalops-tb-abc"
    )
    assert (
        image_reference("evalops-tb-abc", visibility="private")
        == "benchy-private/evalops-tb-abc"
    )
    with pytest.raises(ValueError, match="image cache"):
        validate_image_policy("sometimes", "local")
    with pytest.raises(ValueError, match="image visibility"):
        validate_image_policy("reuse", "public")
    with pytest.raises(ValueError, match="namespace"):
        validate_image_policy("reuse", "private", "../escape")


def test_interrupted_jobs_are_failed_honestly(context):
    job = {
        "job_id": "bjob_interrupted",
        "project_id": context.project.project_id,
        "kind": "benchmark.register",
        "status": "running",
        "phase": "build",
        "message": "building",
        "progress": {"current": 3, "total": 12, "percent": 25},
        "request": {},
        "result": None,
        "error": None,
        "created_at": time.time(),
        "updated_at": time.time(),
        "started_at": time.time(),
        "finished_at": None,
    }
    context.store.save_benchmark_job(job)
    assert context.store.fail_interrupted_benchmark_jobs("restart") >= 1
    recovered = context.store.get_benchmark_job("bjob_interrupted")
    assert recovered["status"] == "failed"
    assert recovered["error"]["type"] == "JobInterrupted"
    assert recovered["result"] is None


def test_api_async_registration_failure_exposes_phase_and_detail(api_client, tmp_path):
    response = api_client.post(
        "/api/v1/benchmarks:register",
        json={
            "name": "missing-suite",
            "source": str(tmp_path / "does-not-exist"),
            "async_job": True,
        },
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]

    deadline = time.time() + 5
    job = None
    while time.time() < deadline:
        job = api_client.get(f"/api/v1/benchmarks/jobs/{job_id}").json()
        if job["terminal"]:
            break
        time.sleep(0.05)

    assert job and job["status"] == "failed", job
    assert job["error"]["type"] == "FileNotFoundError"
    assert job["error"]["phase"] == "load"
    assert "does-not-exist" in job["error"]["message"]
    events = api_client.get(
        f"/api/v1/benchmarks/jobs/{job_id}/events"
    ).json()["items"]
    assert any(event["kind"] == "benchmark.job.error" for event in events)


def test_api_async_registration_succeeds_with_license_and_health_fields(
    api_client, context, tmp_path
):
    task_dir = _tb_task_dir(tmp_path, "api-licensed", license="BSD-3-Clause")
    response = api_client.post(
        "/api/v1/benchmarks:register",
        json={
            "name": "api-tb-license",
            "terminal_bench": True,
            "task_dirs": [str(task_dir)],
            "build_images": False,
            "async_job": True,
        },
    )
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]

    deadline = time.time() + 10
    job = None
    while time.time() < deadline:
        job = api_client.get(f"/api/v1/benchmarks/jobs/{job_id}").json()
        if job["terminal"]:
            break
        time.sleep(0.05)

    assert job and job["status"] == "succeeded", job
    assert job["result"]["license"] == "BSD-3-Clause"
    assert job["progress"]["percent"] == 100

    catalog = api_client.get("/api/v1/benchmarks").json()["items"]
    entry = next(
        item
        for item in catalog
        if item["benchmark"]["benchmark_id"] == job["result"]["benchmark_id"]
    )
    assert entry["benchmark"]["license"] == "BSD-3-Clause"
    task = entry["latest"]["tasks"][0]
    assert "health_detail" in task
    assert "health_checks" in task

    health = api_client.get(
        f"/api/v1/benchmarks/{job['result']['benchmark_id']}/versions/"
        f"{job['result']['version']['version']}/health"
    ).json()
    assert "broken" in health


def test_benchmark_ui_surfaces_gate_failures_and_job_progress():
    js = (WEB / "assets" / "app.js").read_text(encoding="utf-8")

    assert "Register benchmark" in js
    assert "Run health gates" in js
    assert "bench-job-panel" in js
    assert "benchmarkHealthDetail" in js
    assert "health_checks" in js
    assert "failed gates:" in js
    assert "Benchmark job failed" in js
    assert "/benchmarks/jobs/" in js
    assert "async_job: true" in js
    assert "reuse local image" in js
    assert "rebuild (no cache)" in js
