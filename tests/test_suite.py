"""Suite manifests: parsing, validation, credential resolution, and a full run."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from evalops.adapters.fake import FakeAdapter
from evalops.core.env import parse_dotenv, resolve_secret
from evalops.core.hashing import canonical_json
from evalops.core.models import RunConfig
from evalops.core.secretstore import SecretStore
from evalops.exec.fake import FakeProvider
from evalops.orchestrator.run import RunOrchestrator
from evalops.suite import LOCAL, TERMINAL_BENCH, SuiteError, load_suite

TEST = "def test_solution():\n    assert open('solution.txt').read().strip() == 'hello'\n"


def write_task(root: Path, task_id: str) -> Path:
    path = root / f"{task_id}.json"
    path.write_text(
        json.dumps(
            {
                "task": {
                    "task_id": task_id,
                    "instruction": f"write hello to solution.txt ({task_id})",
                    "base_image": "python:3.11-slim",
                    "setup": [],
                    "test_command": "python -m pytest -q",
                    "workdir": "/workspace",
                    "files": {"test_solution.py": TEST},
                    "network": False,
                    "timeout_seconds": 120,
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def write_gold(root: Path, task_id: str) -> Path:
    path = root / f"{task_id}.gold.json"
    path.write_text(
        json.dumps(
            {
                "task_id": task_id,
                "gold_patch": canonical_json({"format": "fsdiff/1", "changes": {"solution.txt": "hello"}}),
                "gold_tests": {"test_solution.py": TEST},
            }
        ),
        encoding="utf-8",
    )
    return path


def write_suite(root: Path, tasks: list[dict], **extra) -> Path:
    payload = {"name": "demo-suite", "tasks": tasks, "provider": "fake", "harness": "fake", **extra}
    path = root / "suite.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


# ------------------------------------------------------------------- manifests


def test_manifest_infers_task_kinds(tmp_path):
    task_path = write_task(tmp_path, "alpha")
    tb_dir = tmp_path / "tb-task"
    (tb_dir / "environment").mkdir(parents=True)
    (tb_dir / "task.toml").write_text('schema_version = "2.0"\n', encoding="utf-8")

    suite_path = write_suite(
        tmp_path,
        [{"path": str(task_path), "gold": str(write_gold(tmp_path, "alpha"))}, {"path": str(tb_dir)}],
    )
    suite = load_suite(suite_path)

    kinds = {t.kind for t in suite.tasks}
    assert kinds == {LOCAL, TERMINAL_BENCH}
    assert len(suite.tasks) == 2


def test_relative_paths_resolve_against_the_manifest(tmp_path):
    write_task(tmp_path, "alpha")
    write_gold(tmp_path, "alpha")
    suite_path = write_suite(
        tmp_path, [{"path": "alpha.json", "gold": "alpha.gold.json"}]
    )
    suite = load_suite(suite_path)
    assert suite.tasks[0].path == tmp_path / "alpha.json"
    assert suite.tasks[0].gold == tmp_path / "alpha.gold.json"


def test_manifest_without_tasks_is_refused(tmp_path):
    suite_path = write_suite(tmp_path, [])
    with pytest.raises(SuiteError, match="no tasks"):
        load_suite(suite_path)


def test_missing_task_path_is_refused(tmp_path):
    suite_path = write_suite(tmp_path, [{"path": str(tmp_path / "nope.json")}])
    with pytest.raises(SuiteError, match="does not exist"):
        load_suite(suite_path)


def test_model_harness_needs_an_endpoint(tmp_path):
    write_task(tmp_path, "alpha")
    suite_path = write_suite(
        tmp_path, [{"path": str(write_task(tmp_path, "alpha"))}], harness="mini-swe-agent", base_url=""
    )
    with pytest.raises(SuiteError, match="base_url"):
        load_suite(suite_path)


def test_manifest_keeps_run_settings(tmp_path):
    write_task(tmp_path, "alpha")
    suite_path = write_suite(
        tmp_path,
        [{"path": str(write_task(tmp_path, "alpha"))}],
        max_workers=4,
        trials_per_task=3,
        budget_usd=1.5,
        max_steps=25,
    )
    suite = load_suite(suite_path)
    assert (suite.max_workers, suite.trials_per_task) == (4, 3)
    assert suite.budget_usd == 1.5
    assert suite.max_steps == 25


# ---------------------------------------------------------------- credentials


def test_dotenv_parsing_handles_quotes_comments_and_export():
    values = parse_dotenv(
        "\n".join(
            [
                "# a comment",
                "OPENROUTER_API_KEY=sk-or-v1-abc",
                'QUOTED="quoted value"',
                "export EXPORTED=1",
                "EMPTY=",
            ]
        )
    )
    assert values["OPENROUTER_API_KEY"] == "sk-or-v1-abc"
    assert values["QUOTED"] == "quoted value"
    assert values["EXPORTED"] == "1"
    assert values["EMPTY"] == ""


def test_secret_resolution_prefers_the_environment():
    value, source = resolve_secret("MY_KEY", env={"MY_KEY": "secret"}, env_files=[])
    assert value == "secret"
    assert source == "env:MY_KEY"


def test_secret_resolution_falls_back_to_a_dotenv_file(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("MY_KEY=from-file\n", encoding="utf-8")
    value, source = resolve_secret("MY_KEY", env={}, env_files=[dotenv])
    assert value == "from-file"
    assert source == "file:.env"


def test_secret_resolution_reports_absence():
    value, source = resolve_secret("MY_KEY", env={}, env_files=[])
    assert value == ""
    assert source == "missing"


# --------------------------------------------------------------- running one


def test_suite_runs_end_to_end_offline(tmp_path):
    """A suite is one command: load tasks, install gold, run, bundle, report."""
    from evalops.cli import _load_suite_tasks

    for task_id in ("alpha", "beta"):
        write_task(tmp_path, task_id)
        write_gold(tmp_path, task_id)
    suite_path = write_suite(
        tmp_path,
        [
            {"path": str(tmp_path / "alpha.json"), "gold": str(tmp_path / "alpha.gold.json")},
            {"path": str(tmp_path / "beta.json"), "gold": str(tmp_path / "beta.gold.json")},
        ],
        max_workers=2,
    )
    suite = load_suite(suite_path)

    secrets = SecretStore(tmp_path / "secrets")
    tasks, recipes, _golds = _load_suite_tasks(suite, secrets)
    assert sorted(tasks) == ["alpha", "beta"]
    assert secrets.has_gold("alpha")

    scripts = {
        "alpha": ["echo hello > solution.txt"],
        "beta": ["echo hello > solution.txt"],
    }
    adapter = FakeAdapter(scripts=scripts)
    config = RunConfig(
        run_id="suite-run",
        tasks=list(tasks),
        harness="fake",
        model="fake-model",
        provider="fake",
        max_workers=2,
    )
    result = RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=secrets,
        root_dir=tmp_path / "runs",
        config=config,
        tasks=tasks,
        recipes=recipes,
    ).execute()

    assert result.summary["passed"] == 2
    assert result.summary["excluded"] == 0
    assert result.bundle_ok, result.bundle_errors
    assert [r.task_id for r in result.results] == ["alpha", "beta"]


def test_suite_rejects_a_local_task_without_gold(tmp_path):
    from evalops.cli import _load_suite_tasks

    write_task(tmp_path, "alpha")
    suite_path = write_suite(tmp_path, [{"path": str(tmp_path / "alpha.json")}])
    suite = load_suite(suite_path)
    secrets = SecretStore(tmp_path / "secrets")

    with pytest.raises(SuiteError, match="gold"):
        _load_suite_tasks(suite, secrets)
