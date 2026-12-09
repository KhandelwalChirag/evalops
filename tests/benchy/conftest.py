"""Shared fixtures for the Benchy acceptance suite (offline, no Docker)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from benchy.benchmarks import ensure_builtins
from benchy.config import Settings
from benchy.context import AppContext
from benchy.domain import HarnessRecord
from benchy.states import ManifestStatus


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    s = Settings.load(tmp_path / "home")
    s.runtime = "simulated"
    s.sim_delay = 0.0
    s.worker_poll_s = 0.02
    s.lease_ttl_s = 5
    s.heartbeat_s = 1
    s.max_workers = 2
    s.auto_worker = False
    return s


@pytest.fixture
def context(settings: Settings):
    ctx = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        yield ctx
    finally:
        ctx.close()


@pytest.fixture
def frozen_harness(context: AppContext) -> HarnessRecord:
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id,
        repo_url="fixture://demo-harness",
    )
    agent, record = context.onboarding.start_scan(
        source_id=source.source_id, benchmark_family="terminal-bench"
    )
    assert record.status in {ManifestStatus.GATED, ManifestStatus.FROZEN}, record.unsupported_reason
    if record.status is ManifestStatus.GATED:
        record = context.onboarding.freeze(record.manifest_id)
    return record


@pytest.fixture
def builtins(context: AppContext):
    return ensure_builtins(context.store, context.settings, context.project.project_id)


@pytest.fixture
def run_factory(context: AppContext, frozen_harness: HarnessRecord, builtins):
    def make(
        *,
        benchmark: str = "terminal_bench",
        models: list[str] | None = None,
        tasks: list[str] | None = None,
        trials_per_task: int = 1,
        metadata: dict | None = None,
        budget: dict | None = None,
        verification: dict | None = None,
        concurrency: dict | None = None,
        retries: dict | None = None,
        start: bool = True,
        harness: HarnessRecord | None = None,
    ):
        bmv = builtins[benchmark]
        selected_tasks = tasks or bmv.task_ids
        run = context.runs.create(
            project_id=context.project.project_id,
            harness_manifest_id=(harness or frozen_harness).manifest_id,
            arms=[
                {
                    "benchmark_version_id": bmv.benchmark_version_id,
                    "model_ids": models or ["fixture-model"],
                }
            ],
            benchmark_version_id=bmv.benchmark_version_id,
            task_ids=selected_tasks,
            trials_per_task=trials_per_task,
            budget=budget or {"max_usd": 5.0, "max_prompt_tokens": 500_000},
            concurrency=concurrency or {"max_trials": 2, "max_per_node": 2},
            verification=verification or {"repeats": 2},
            retries=retries or {},
            metadata=metadata or {},
        )
        context.runs.plan(run.run_id)
        if start:
            context.runs.start(run.run_id)
        return run

    return make


@pytest.fixture
def git_repo(tmp_path: Path):
    """Factory: a real (throwaway) git repo the handoff scanner can clone."""

    def make(name: str, files: dict[str, str]) -> Path:
        repo = tmp_path / name
        repo.mkdir()
        for filename, content in files.items():
            (repo / filename).write_text(content)
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)
        return repo

    return make


@pytest.fixture
def api_client(context: AppContext):
    from fastapi.testclient import TestClient

    from benchy.api import create_app

    app = create_app(context.settings, context=context, start_worker=False)
    with TestClient(app) as client:
        yield client
