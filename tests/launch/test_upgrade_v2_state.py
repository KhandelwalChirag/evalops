"""Upgrade/migration gate: open a real Benchy 2.0.0 home with current code.

The fixture under ``tests/fixtures/upgrade/v2.0.0`` was produced by
``scripts/launch/refresh_upgrade_fixture.py`` from a completed ``benchy demo``
run on the v2.0.0 release commit. This test does not regenerate it: it
decompresses the frozen SQLite dump, restores the self-contained evidence
bundle, and proves the current code can still read the old measurement and write
new state beside it.
"""

from __future__ import annotations

import gzip
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from benchy.config import Settings
from benchy.context import AppContext
from benchy.states import RunStatus, TrialState, Verdict

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "upgrade" / "v2.0.0"
REQUIRED_TABLES = {
    "projects",
    "sources",
    "harnesses",
    "benchmarks",
    "benchmark_versions",
    "tasks",
    "runs",
    "trials",
    "events",
    "artifacts",
    "checkpoints",
    "setup_sessions",
}


def _materialize(home: Path) -> tuple[str, Path]:
    """Restore the frozen v2.0.0 home; return (run_id, bundle_path)."""
    sql = gzip.decompress((FIXTURE / "state.sql.gz").read_bytes()).decode("utf-8")
    database = home / "benchy.db"
    connection = sqlite3.connect(str(database))
    try:
        connection.executescript(sql)
        connection.commit()
        row = connection.execute(
            "SELECT run_id, recovery_json FROM runs WHERE status='COMPLETED' "
            "ORDER BY finished_at DESC LIMIT 1"
        ).fetchone()
        assert row, "fixture contains no completed run"
        run_id, recovery_json = row
        bundle = home / "runs" / run_id / "bundle"
        bundle.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(FIXTURE / "bundle", bundle)
        recovery = json.loads(recovery_json or "{}")
        recovery.setdefault("bundle", {})["path"] = str(bundle)
        connection.execute(
            "UPDATE runs SET recovery_json=? WHERE run_id=?",
            (json.dumps(recovery, sort_keys=True), run_id),
        )
        connection.commit()
    finally:
        connection.close()
    return run_id, bundle


@pytest.fixture
def upgraded_home(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    run_id, bundle = _materialize(home)
    settings = Settings.load(home)
    settings.runtime = "simulated"
    settings.sim_delay = 0.0
    settings.worker_poll_s = 0.02
    settings.auto_worker = False
    context = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        yield context, run_id, bundle
    finally:
        context.close()


def test_v2_state_opens_and_preserves_the_measurement(upgraded_home):
    context, run_id, bundle = upgraded_home
    run = context.store.get_run(run_id)
    assert run.status is RunStatus.COMPLETED

    trials = context.store.list_trials(run_id)
    assert len(trials) == 2
    assert all(trial.state is TrialState.VERDICT for trial in trials)
    assert all(trial.verdict is Verdict.PASS for trial in trials)
    assert all(trial.excluded is False for trial in trials)
    assert all(trial.evidence for trial in trials)

    # The stored projection still reports the honest denominator and repeats.
    report = context.store.get_report(run_id)
    summary = report["json"]
    assert summary["denominator"]["passed"] == 2
    assert summary["denominator"]["scored"] == 2
    assert summary["denominator"]["excluded"] == 0
    assert summary["verification"]["repeats_per_trial"] == 2
    assert summary["verification"]["unstable_trials"] == 0
    assert "# Benchy report" in report["md"]

    # ... and the portable bundle still verifies without the old process.
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["schema_version"] == 1
    assert manifest["run_id"] == run_id
    assert manifest["summary"]["denominator"]["passed"] == 2


def test_current_code_writes_new_state_into_the_upgraded_home(upgraded_home):
    context, old_run_id, old_bundle = upgraded_home
    versions = context.store.list_benchmark_versions("bmk_terminal_bench_lite")
    assert versions, "built-in Terminal-Bench version was not ensured on the upgraded home"
    terminal = versions[-1]

    body = {
        "repo_url": "fixture://demo-harness",
        "benchmark_version_ids": [terminal.benchmark_version_id],
        "scope": "subset",
        "task_ids": [terminal.task_ids[0]],
        "model_ref": "fixture-model",
        "assistant_harness": "builtin",
        "trials_per_task": 1,
        "verification_repeats": 2,
        "max_usd": 5.0,
        "max_wall_clock_s": 600,
        "auto_start": True,
    }
    session = context.setup().create_session(body, project_id=context.project.project_id)
    assert session["session_id"]
    context.worker.drain(timeout_s=90)
    final = context.setup().get_session(session["session_id"])
    new_run_id = final["run_id"]
    assert new_run_id and new_run_id != old_run_id
    assert final["progress"]["run_status"] == RunStatus.COMPLETED.value
    assert final["progress"]["totals"]["passed"] == 1

    # The new write must not mutate or hide the old run or its evidence.
    assert context.store.get_run(old_run_id).status is RunStatus.COMPLETED
    assert len(context.store.list_trials(old_run_id)) == 2
    assert context.evidence.verify_bundle(old_bundle).ok
    assert old_run_id in {
        run.run_id for run in context.store.list_runs(project_id=context.project.project_id)
    }


def test_upgraded_database_has_integrity_and_current_tables(upgraded_home):
    context, _run_id, _bundle = upgraded_home
    connection = sqlite3.connect(str(context.settings.db_path))
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert REQUIRED_TABLES <= tables
        # Repeatable reads after the additive schema pass.
        assert connection.execute("SELECT COUNT(*) FROM runs").fetchone()[0] >= 1
    finally:
        connection.close()
