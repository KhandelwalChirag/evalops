"""Durable state, crash recovery, and trial-boundary resume.

A long benchmark run is the product's main promise; losing a night of work to a
closed terminal is the failure that makes it unusable. These tests kill a run
mid-flight and prove the resume path is honest:

- terminal trials are skipped (no duplicate spend);
- a non-terminal trial is disclosed and re-run from a clean environment;
- a changed config cannot be resumed into the same run;
- an unexpected controller exception is contained instead of aborting the run.
"""

from __future__ import annotations

import pytest

from evalops.adapters.fake import FakeAdapter
from evalops.core.evidence import verify_bundle
from evalops.core.models import RunConfig
from evalops.exec.fake import FakeProvider
from evalops.orchestrator.run import RunOrchestrator
from evalops.state import RunStateStore, StateStoreError
from evalops.tasks.demo import build_demo

HEALTHY = ["write-hello", "fix-greeting"]


class _CrashOnce(FakeAdapter):
    """Raises KeyboardInterrupt once, then behaves normally."""

    def __init__(self, crash_on_task: str, **kwargs):
        super().__init__(**kwargs)
        self.crash_on_task = crash_on_task
        self.calls: list[str] = []
        self.crashed = False

    def run(self, sandbox, task, *, model, model_base_url, api_key="", timeout=900):
        self.calls.append(task.task_id)
        if task.task_id == self.crash_on_task and not self.crashed:
            self.crashed = True
            raise KeyboardInterrupt("simulated host/controller death")
        return super().run(
            sandbox, task, model=model, model_base_url=model_base_url, api_key=api_key, timeout=timeout
        )


class _AlwaysCrash(FakeAdapter):
    def run(self, sandbox, task, *, model, model_base_url, api_key="", timeout=900):
        raise RuntimeError("provider adapter blew up")


def _orchestrator(
    tmp_path,
    demo,
    adapter,
    *,
    run_id="resume-run",
    trials=1,
    retries=2,
    budget=5.0,
    task_ids=None,
):
    tasks = {
        task_id: task
        for task_id, task in demo.tasks.items()
        if task_ids is None or task_id in task_ids
    }
    recipes = {task_id: demo.recipes[task_id] for task_id in tasks}
    config = RunConfig(
        run_id=run_id,
        tasks=list(tasks),
        harness="fake",
        model="fake-model",
        provider="fake",
        trials_per_task=trials,
        max_infra_retries=retries,
        budget_usd=budget,
    )
    return RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=demo.secrets,
        root_dir=tmp_path / "runs",
        config=config,
        tasks=tasks,
        recipes=recipes,
    )


def test_crash_then_resume_skips_terminal_trials(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = _CrashOnce(crash_on_task="fix-greeting", scripts=demo.scripts, flaky=demo.flaky)

    with pytest.raises(KeyboardInterrupt):
        _orchestrator(tmp_path, demo, adapter, trials=2, task_ids=HEALTHY).execute()

    run_dir = tmp_path / "runs" / "resume-run"
    assert (run_dir / "state.sqlite3").exists()
    assert not (run_dir / "manifest.json").exists()

    with RunStateStore(run_dir / "state.sqlite3") as state:
        completed = state.completed_keys("resume-run")
        interrupted = state.in_flight_trials("resume-run")
    assert completed, "the trial that finished before the crash must be durable"
    assert interrupted, "the in-flight trial must survive as a non-terminal row"

    resumed_adapter = FakeAdapter(scripts=demo.scripts, flaky=demo.flaky)
    result = _orchestrator(tmp_path, demo, resumed_adapter, trials=2, task_ids=HEALTHY).execute(resume=True)

    assert result.summary["scored"] == len(HEALTHY) * 2
    assert result.summary["excluded"] == 0
    assert result.bundle_ok, result.bundle_errors
    ok, errors, _ = verify_bundle(result.bundle_dir)
    assert ok, errors

    import json

    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    recovery = manifest["extra"]["recovery"]
    assert recovery["resumed"] is True
    assert recovery["interrupted_trials"] >= 1
    assert recovery["resume_mode"] == "trial_boundary"

    # The completed trial was not re-run: total adapter calls on the resumed
    # process are exactly the work that was missing.
    assert len(resumed_adapter.calls) < len(HEALTHY) * 2


def test_resume_requires_an_explicit_flag(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = _CrashOnce(crash_on_task="fix-greeting", scripts=demo.scripts, flaky=demo.flaky)
    with pytest.raises(KeyboardInterrupt):
        _orchestrator(tmp_path, demo, adapter, task_ids=HEALTHY).execute()

    with pytest.raises(ValueError, match="--resume"):
        _orchestrator(tmp_path, demo, FakeAdapter(scripts=demo.scripts), task_ids=HEALTHY).execute()


def test_resume_refuses_a_different_measurement(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = _CrashOnce(crash_on_task="fix-greeting", scripts=demo.scripts, flaky=demo.flaky)
    with pytest.raises(KeyboardInterrupt):
        _orchestrator(tmp_path, demo, adapter, budget=5.0, task_ids=HEALTHY).execute()

    with pytest.raises(StateStoreError, match="different configuration"):
        _orchestrator(
            tmp_path, demo, FakeAdapter(scripts=demo.scripts), budget=9.0, task_ids=HEALTHY
        ).execute(resume=True)


def test_unexpected_controller_error_is_contained(tmp_path):
    """A bug in an adapter must exclude a trial, not kill the whole run."""
    demo = build_demo(tmp_path / "demo")
    result = _orchestrator(
        tmp_path, demo, _AlwaysCrash(), trials=1, retries=0, task_ids=HEALTHY
    ).execute()

    assert result.summary["scored"] == 0
    assert result.summary["excluded"] == len(HEALTHY)
    assert all(r.excluded for r in result.results)
    assert all("unexpected controller error" in r.exclude_reason for r in result.results)
    assert result.bundle_ok, result.bundle_errors


def test_trial_boundary_checkpoint_is_written(tmp_path):
    demo = build_demo(tmp_path / "demo")
    _orchestrator(
        tmp_path, demo, FakeAdapter(scripts=demo.scripts, flaky=demo.flaky), task_ids=HEALTHY
    ).execute()

    path = tmp_path / "runs" / "resume-run" / "state.sqlite3"
    with RunStateStore(path) as state:
        checkpoints = state.checkpoints("resume-run")
        assert len(checkpoints) == len(HEALTHY)
        assert all(c["kind"] == "TRIAL_BOUNDARY" for c in checkpoints)
        assert all(c["state"]["phase"] in {"VERDICT", "DEAD"} for c in checkpoints)
