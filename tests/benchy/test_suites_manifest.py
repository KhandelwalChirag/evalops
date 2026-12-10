"""Contract for the repository ``local-12`` suite manifest (card t_11337071).

The suite is a fixture object: twelve read-derive tasks, one versioned manifest,
and a deterministic stand-in solution per task. These tests prove the object is
valid, that every task is solvable and verifiable without Docker, and that the
honest-denominator rules (counted vs excluded, health evidence) are enforced.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from benchy import fake_model
from benchy.cli import main
from benchy.domain import TaskDef
from benchy.states import FailureClass, Verdict
from benchy.suites import load_suite, validate_manifest_file

SUITE_NAME = "local-12"
TASK_IDS = [
    "sum-csv-column",
    "dedupe-lines",
    "extract-config-field",
    "top-word",
    "csv-to-jsonl",
    "epoch-to-iso",
    "merge-json-settings",
    "file-sha256",
    "error-lines",
    "range-sum",
    "sort-semver-lines",
    "count-log-levels",
]
# Hand-pinned answers, so a fixture generator regression cannot silently move
# the goalpost with the verifier's expected.txt.
PINNED_ARTIFACTS = {
    "sum-csv-column": "50\n",
    "dedupe-lines": "alpha\nbeta\ngamma\ndelta\n",
    "extract-config-field": "8080\n",
    "top-word": "blue\n",
    "csv-to-jsonl": '{"age":36,"id":1,"name":"Ada"}\n{"age":45,"id":2,"name":"Grace"}\n',
    "epoch-to-iso": "1970-01-01T00:00:00Z\n1970-01-02T00:00:00Z\n2023-11-14T22:13:20Z\n",
    "merge-json-settings": (
        '{\n  "a": 1,\n  "b": {\n    "x": 1,\n    "y": 20,\n    "z": 30\n  },\n  "c": 4\n}\n'
    ),
    "file-sha256": "285567acae65d96948d1a8be08d924444a981ab0fdc982884cf0504b5a715901\n",
    "error-lines": (
        "2026-01-01T00:00:02 ERROR disk full\n2026-01-01T00:00:04 ERROR connection reset\n"
    ),
    "range-sum": "6\n",
    "sort-semver-lines": "0.9.9\n1.2.0\n1.2.1\n1.10.0\n2.0.0\n",
    "count-log-levels": "ERROR 2\nINFO 2\nWARN 1\n",
}


def _copy_suite(tmp_path: Path) -> Path:
    """A mutable copy of the shipped suite, for negative-path manifests."""
    target = tmp_path / SUITE_NAME
    shutil.copytree(load_suite(SUITE_NAME).directory, target)
    return target / "suite.json"


def _read(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data), encoding="utf-8")


def _task_def(task_id: str, task: dict) -> TaskDef:
    return TaskDef(
        task_id=task_id,
        benchmark_version_id="bmkv_local12",
        instruction=task["instruction"],
        environment=dict(task["environment"]),
        verification=dict(task["verification"]),
        resources=dict(task["resources"]),
        metadata=dict(task.get("metadata") or {}),
    )


def test_local12_manifest_is_valid_and_counts_twelve_tasks() -> None:
    suite = load_suite(SUITE_NAME)
    assert suite.manifest["schema_version"] == 1
    assert suite.name == SUITE_NAME
    assert suite.version == "1.0.0"
    assert suite.counted == len(suite.task_paths) == 12
    assert suite.task_ids == TASK_IDS
    assert suite.manifest["excluded"] == []
    assert set(suite.health) == set(TASK_IDS)
    assert all(entry == {"status": "unmeasured"} for entry in suite.health.values())
    defaults = suite.manifest["defaults"]
    assert defaults["repo"] == "fixture://benchy"
    assert defaults["harness"] == "fixture://demo-harness"
    assert defaults["model"] == "fixture-model"
    assert defaults["runtime"] == "auto"
    assert defaults["trials"] == 1
    assert defaults["concurrency"] == 2
    assert defaults["verify_repeats"] == 2
    assert "fixture" in suite.description.lower()
    assert "not a model-quality claim" in suite.description.lower()
    assert validate_manifest_file(suite.manifest_path) == []


def test_every_suite_task_has_a_fixture_solution() -> None:
    suite = load_suite(SUITE_NAME)
    definitions = dict(suite.task_definitions())
    assert list(definitions) == TASK_IDS
    for task_id in TASK_IDS:
        assert task_id in fake_model._SOLUTIONS
        solution = fake_model.solution_for(task_id)
        # No suite task may fall through to the unknown fallback.
        assert solution != fake_model._UNKNOWN_SOLUTION
        task = definitions[task_id]
        artifact = task["verification"]["copy_paths"][0]
        assert solution == {artifact: PINNED_ARTIFACTS[task_id]}
        assert task["secrets"]["gold_files"] == {artifact: PINNED_ARTIFACTS[task_id]}
    assert fake_model.solution_for("no-such-suite-task") == fake_model._UNKNOWN_SOLUTION


def test_fixture_solution_passes_task_verifier_and_empty_workspace_fails(context) -> None:
    # The card requires this proof to run without Docker: the simulated runtime
    # drives the local process sandbox, never a container.
    assert context.groups.driver == "process"
    suite = load_suite(SUITE_NAME)
    for task_id, task in suite.task_definitions():
        definition = _task_def(task_id, task)
        solution = fake_model.solution_for(task_id)
        passed = context.verifier.run(
            run_id=f"run_{task_id}",
            trial_id=f"trial_{task_id}_solution",
            task=definition,
            secrets=task["secrets"],
            artifacts=solution,
            repeats=1,
        )
        assert passed.verdict is Verdict.PASS, (
            task_id,
            passed.detail,
            [repeat.output for repeat in passed.repeats],
        )
        failed = context.verifier.run(
            run_id=f"run_{task_id}",
            trial_id=f"trial_{task_id}_empty",
            task=definition,
            secrets=task["secrets"],
            artifacts={},
            repeats=1,
        )
        assert failed.verdict is Verdict.FAIL, (
            task_id,
            failed.detail,
            [repeat.output for repeat in failed.repeats],
        )


def test_removing_a_task_without_an_exclusion_record_is_rejected(tmp_path: Path) -> None:
    manifest_path = _copy_suite(tmp_path)
    data = _read(manifest_path)
    assert data["tasks"].pop(7) == "tasks/file-sha256.json"
    _write(manifest_path, data)
    errors = validate_manifest_file(manifest_path)
    assert any("counted is 12 but tasks has 11 entries" in error for error in errors), errors
    assert any("file-sha256" in error and "exclusion" in error for error in errors), errors

    # The honest path: drop the count and record an exclusion with real,
    # digest-matched evidence.
    evidence = manifest_path.parent / "health" / "file-sha256.json"
    evidence.write_text('{"task_id": "file-sha256", "status": "broken"}\n', encoding="utf-8")
    data["counted"] = len(data["tasks"])
    data["excluded"] = [
        {
            "task_id": "file-sha256",
            "class": FailureClass.TASK_FLAKY.value,
            "reason": "fixture excluded by the validator contract test",
            "evidence": {
                "path": "health/file-sha256.json",
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            },
        }
    ]
    _write(manifest_path, data)
    assert validate_manifest_file(manifest_path) == []


def test_unmeasured_health_cannot_carry_evidence(tmp_path: Path) -> None:
    manifest_path = _copy_suite(tmp_path)
    data = _read(manifest_path)
    data["health"]["sum-csv-column"] = {
        "status": "unmeasured",
        "measured_at": "2026-12-08",
        "evidence": {"path": "health/sum-csv-column.json", "sha256": "0" * 64},
    }
    data["health"]["dedupe-lines"] = {
        "status": "healthy",
        "evidence": {"path": "health/absent.json", "sha256": "0" * 64},
    }
    _write(manifest_path, data)
    errors = validate_manifest_file(manifest_path)
    assert any("unmeasured" in error and "measured_at" in error for error in errors), errors
    assert any("unmeasured" in error and "evidence" in error for error in errors), errors
    assert any("measured_at as YYYY-MM-DD" in error for error in errors), errors
    assert any("health/absent.json" in error and "does not exist" in error for error in errors)


def _excluded_manifest(tmp_path: Path) -> tuple[Path, dict]:
    manifest_path = _copy_suite(tmp_path)
    data = _read(manifest_path)
    removed = data["tasks"].pop()
    task_id = Path(removed).stem
    evidence = manifest_path.parent / "health" / f"{task_id}.json"
    evidence.write_text(f'{{"task_id": "{task_id}", "status": "broken"}}\n', encoding="utf-8")
    data["counted"] = len(data["tasks"])
    data["excluded"] = [
        {
            "task_id": task_id,
            "class": FailureClass.TASK_FLAKY.value,
            "reason": "fixture task is flaky under the validator contract test",
            "evidence": {
                "path": f"health/{task_id}.json",
                "sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
            },
        }
    ]
    _write(manifest_path, data)
    return manifest_path, data


def test_exclusion_requires_class_reason_and_matching_evidence(tmp_path: Path) -> None:
    manifest_path, data = _excluded_manifest(tmp_path)
    assert validate_manifest_file(manifest_path) == []

    entry = data["excluded"][0]
    missing_class = {key: value for key, value in entry.items() if key != "class"}
    variants = [
        (missing_class, "FailureClass"),
        ({**entry, "class": "MADE_UP"}, "FailureClass"),
        ({**entry, "class": FailureClass.NONE.value}, "NONE"),
        ({**entry, "reason": "   "}, "reason"),
        ({**entry, "evidence": {**entry["evidence"], "sha256": "f" * 64}}, "sha256"),
        (
            {**entry, "evidence": {"path": "../suite.json", "sha256": "0" * 64}},
            "inside the suite directory",
        ),
    ]
    for broken_entry, needle in variants:
        _write(manifest_path, {**data, "excluded": [broken_entry]})
        errors = validate_manifest_file(manifest_path)
        assert any(needle in error for error in errors), (broken_entry, errors)

    _write(manifest_path, data)
    assert validate_manifest_file(manifest_path) == []


def test_manifest_rejects_unknown_keys(tmp_path: Path) -> None:
    manifest_path = _copy_suite(tmp_path)
    data = _read(manifest_path)
    data["counted_tasks"] = 12
    data["defaults"]["verfiy_repeats"] = 2
    data["health"]["sum-csv-column"]["checked"] = True
    _write(manifest_path, data)
    errors = validate_manifest_file(manifest_path)
    assert any("unknown key 'counted_tasks'" in error for error in errors), errors
    assert any("defaults: unknown key 'verfiy_repeats'" in error for error in errors), errors
    assert any("health['sum-csv-column']: unknown key 'checked'" in error for error in errors), errors


def test_suites_cli_lists_shows_and_validates(capsys) -> None:
    assert main(["suites", "validate", SUITE_NAME]) == 0
    assert "OK local-12: 12 counted task(s), 0 excluded" in capsys.readouterr().out

    assert main(["suites", "validate", SUITE_NAME, "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True and payload["errors"] == []

    assert main(["suites", "show", SUITE_NAME, "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["task_ids"] == TASK_IDS
    assert shown["counted"] == 12

    assert main(["suites", "list"]) == 0
    assert SUITE_NAME in capsys.readouterr().out

    assert main(["suites", "validate", "no-such-suite"]) == 2
