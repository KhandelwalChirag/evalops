"""The task-lite suite must be three *read -> derive* artifact tasks.

Each task is scored only by an artifact verifier, so three surfaces have to
agree: the instruction names the artifact and the input files it must be
derived from, ``gold_files`` holds the content that instruction asks for, and
the verifier rejects every other content.

The last point is the reason the suite exists: a verifier that accepted a
constant would make the task a copy of the harness-matrix greeting fixture and
add no distinct task to the live store. So every task is probed with the
constant an agent would write if it never read its inputs (``43`` for a
``17 + 25`` sum, ``4`` for a three-line file, one half of a JSON merge).

Tolerance is deliberately narrow: one trailing newline on a text artifact,
nothing else. ``register_local_suite`` derives the benchmark-version id from
the suite path + version only, so editing task bytes without bumping
``suite.json`` would rewrite the previous ``bmkv_`` row in place; the version
must therefore be present and non-blank.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE_ROOT = REPO_ROOT / "benchy" / "fixtures" / "task-lite"
TASK_FILES = ("sum-two-files.json", "count-lines.json", "merge-json-keys.json")

# Contents each verifier must accept, and the ones it must reject. The
# "rejected" first entry is the constant a non-reading agent would write.
CASES: dict[str, dict[str, list[str]]] = {
    "sum-two-files.json": {
        "accepted": ["42", "42\n"],
        "rejected": [
            "43",  # constant: one more than the real sum
            "17",  # read only a.txt
            "25",  # read only b.txt
            "42\n\n",  # more than one trailing newline
            " 42",
            "42 ",
            "42\r\n",
            "",
        ],
    },
    "count-lines.json": {
        "accepted": ["3", "3\n"],
        "rejected": [
            "4",  # constant: counted the trailing newline as a line
            "2",
            "0",
            "alpha\nbeta\ngamma",  # echoed the file instead of counting it
            "3\n\n",
            "3\r\n",
            "3 ",
            "",
        ],
    },
    "merge-json-keys.json": {
        "accepted": [
            '{"a": 1, "b": 2}',
            '{"b": 2, "a": 1}',  # key order is not the contract
            '{\n  "a": 1,\n  "b": 2\n}\n',
        ],
        "rejected": [
            '{"a": 1}',  # constant: copied only left.json
            '{"b": 2}',  # copied only right.json
            '{"a": 1, "b": 3}',
            '{"a": 1, "b": 2, "c": 3}',
            "{}",
            "not json",
            "",
        ],
    },
}


def _load(name: str) -> dict:
    return json.loads((FIXTURE_ROOT / name).read_text(encoding="utf-8"))


@pytest.fixture(params=TASK_FILES)
def task(request: pytest.FixtureRequest) -> dict:
    return _load(request.param)


def _declared_artifact(task: dict) -> str:
    golds = list(task["secrets"]["gold_files"])
    assert len(golds) == 1, "each task scores exactly one artifact"
    return golds[0]


def _run(task: dict, workspace: Path, content: str | None) -> subprocess.CompletedProcess[str]:
    (workspace / "verify.py").write_text(
        task["secrets"]["verifier_files"]["verify.py"], encoding="utf-8"
    )
    if content is not None:
        (workspace / _declared_artifact(task)).write_text(content, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "verify.py"],
        cwd=workspace,
        capture_output=True,
        text=True,
        timeout=60,
    )


# -- suite shape -------------------------------------------------------------


def test_suite_lists_exactly_the_three_task_files() -> None:
    suite = json.loads((FIXTURE_ROOT / "suite.json").read_text(encoding="utf-8"))
    assert suite["name"] == "task-lite"
    assert suite["tasks"] == list(TASK_FILES)
    assert suite["requirements"]["network"] is False


def test_suite_declares_a_version() -> None:
    """No blank version: it is half of the ``bmkv_`` id (path + version)."""
    suite = json.loads((FIXTURE_ROOT / "suite.json").read_text(encoding="utf-8"))
    version = suite.get("version")
    assert isinstance(version, str)
    assert version.strip() == version
    assert version


# -- task shape --------------------------------------------------------------


def test_task_is_artifact_verified_against_gold(task: dict) -> None:
    artifact = _declared_artifact(task)
    verification = task["verification"]
    assert verification["mode"] == "artifact"
    assert verification["command"] == "python verify.py"
    assert artifact in verification["copy_paths"]
    assert task["secrets"]["verifier_files"]["verify.py"].strip()
    assert task["secrets"]["gold_files"][artifact] == task["secrets"]["gold_files"][artifact].strip()


def test_instruction_names_the_input_files_and_the_artifact(task: dict) -> None:
    """The task must be a derivation: inputs in the image, output named."""
    instruction = task["instruction"]
    files = task["environment"]["files"]
    assert files, "a read->derive task needs input files in the image"
    for name in files:
        assert name in instruction, f"{name} is not named in the instruction"
    assert _declared_artifact(task) in instruction
    assert task["environment"]["network"] is False


# -- verifier behaviour ------------------------------------------------------


def test_gold_passes(task: dict, tmp_path: Path) -> None:
    gold = task["secrets"]["gold_files"][_declared_artifact(task)]
    result = _run(task, tmp_path, gold)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS"


@pytest.mark.parametrize(
    "content",
    [(name, value) for name, cases in CASES.items() for value in cases["accepted"]],
    ids=lambda param: f"{Path(param[0]).stem}={param[1]!r}",
)
def test_verifier_accepts_the_derived_output(tmp_path: Path, content: tuple[str, str]) -> None:
    name, payload = content
    result = _run(_load(name), tmp_path, payload)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "PASS"


@pytest.mark.parametrize(
    "content",
    [(name, value) for name, cases in CASES.items() for value in cases["rejected"]],
    ids=lambda param: f"{Path(param[0]).stem}={param[1]!r}",
)
def test_verifier_rejects_missing_or_underived_artifacts(
    tmp_path: Path, content: tuple[str, str]
) -> None:
    name, payload = content
    result = _run(_load(name), tmp_path, payload)
    assert result.returncode != 0, f"{name} verifier accepted {payload!r}"
    assert "FAIL" in result.stdout


def test_missing_artifact_fails(task: dict, tmp_path: Path) -> None:
    """An unmodified agent workspace must not score: no file, no PASS."""
    result = _run(task, tmp_path, None)
    assert result.returncode != 0
    assert "FAIL" in result.stdout


# -- registration ------------------------------------------------------------


def test_suite_registers_through_register_local_suite(context) -> None:
    """The fixture directory must load on the real registration path.

    Schema drift is the failure mode this catches: a task file the loader
    silently skips (no ``task_id``) would still pass the JSON shape above while
    registering a shorter benchmark.
    """
    from benchy.benchmarks import register_local_suite

    bmv = register_local_suite(
        context.store,
        context.project.project_id,
        FIXTURE_ROOT,
        name="task-lite",
        version="1.0.0",
    )
    assert bmv.verifier_mode == "artifact"
    assert sorted(task.task_id for task in bmv.tasks) == [
        "count-lines",
        "merge-json-keys",
        "sum-two-files",
    ]
    for task in bmv.tasks:
        secrets = context.store.task_secrets(bmv.benchmark_version_id, task.task_id)
        assert secrets["verifier_files"]["verify.py"].strip()
        assert secrets["gold_files"]


def test_doc_records_tasks_and_provenance() -> None:
    doc = (REPO_ROOT / "docs" / "TASK-LITE.md").read_text(encoding="utf-8")
    assert (
        "These are bench-authored fixture tasks, not tasks from an external "
        "benchmark; PASS lines must say so." in doc
    )
    for name in TASK_FILES:
        assert _load(name)["task_id"] in doc, f"{name} is undocumented"
