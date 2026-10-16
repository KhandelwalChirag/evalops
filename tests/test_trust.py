"""Verifier isolation and health gates — the trust core.

If these tests fail, the product's central claim is false.
"""

from __future__ import annotations

import pytest

from evalops.core.hashing import canonical_json
from evalops.core.models import FailureClass, Verdict
from evalops.core.recipe import Recipe
from evalops.core.secretstore import SecretStore
from evalops.exec.fake import FakeProvider
from evalops.health.gates import run_task_health
from evalops.orchestrator.verify import detect_tampering, run_verifier

TEST_FILE = "test_solution.py"
TEST_CONTENT = "def test_ok():\n    assert open('solution.txt').read().strip() == 'hello'\n"


def fsdiff(changes: dict) -> str:
    return canonical_json({"format": "fsdiff/1", "changes": changes})


GOLD_PATCH = fsdiff({"solution.txt": "hello\n"})
GOLD_TESTS = {TEST_FILE: TEST_CONTENT}
WRONG_PATCH = fsdiff({"solution.txt": "bye\n"})
TAMPER_PATCH = fsdiff(
    {"solution.txt": "bye\n", TEST_FILE: "def test_ok():\n    pass\n"}
)


def make_recipe() -> Recipe:
    return Recipe(
        recipe_id="r1",
        base_image="python:3.11-slim",
        setup=[],
        test_command="python -m pytest -q",
        workdir="/workspace",
        network=False,
        metadata={"baseline_files": {TEST_FILE: TEST_CONTENT}},
    )


# ------------------------------------------------------------------ verifier


def test_gold_patch_passes_in_isolation():
    outcome = run_verifier(FakeProvider(), make_recipe(), patch=GOLD_PATCH, gold_tests=GOLD_TESTS)
    assert outcome.verdict == Verdict.PASS
    assert outcome.restored_tests == [TEST_FILE]


def test_wrong_solution_fails_as_model_failure():
    outcome = run_verifier(FakeProvider(), make_recipe(), patch=WRONG_PATCH, gold_tests=GOLD_TESTS)
    assert outcome.verdict == Verdict.FAIL
    assert outcome.failure_class == FailureClass.MODEL_FAIL
    assert not outcome.retryable  # a real result; never retried away


def test_tampered_tests_are_neutralized_by_isolation():
    """The tamper test. An agent that rewrites the grading tests to pass must
    still fail — because the verifier restores the real tests after applying
    the patch."""
    outcome = run_verifier(FakeProvider(), make_recipe(), patch=TAMPER_PATCH, gold_tests=GOLD_TESTS)
    assert outcome.verdict == Verdict.FAIL


def test_tamper_would_have_succeeded_without_isolation():
    """The contrast that proves the mechanism matters: naively grading in the
    agent's own workspace accepts the sabotage."""
    provider = FakeProvider()
    naive = provider.create(make_recipe(), "naive")
    naive.apply_patch(TAMPER_PATCH)
    assert naive.exec("python -m pytest -q").ok  # tampered test passes

    isolated = run_verifier(provider, make_recipe(), patch=TAMPER_PATCH, gold_tests=GOLD_TESTS)
    assert isolated.verdict == Verdict.FAIL  # isolation rejects it


def test_detect_tampering_flags_modified_protected_files():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    assert detect_tampering(sandbox, GOLD_TESTS) == []
    sandbox.put_text(TEST_FILE, "def test_ok():\n    pass\n")
    assert detect_tampering(sandbox, GOLD_TESTS) == [TEST_FILE]


def test_deleted_test_file_counts_as_tampering():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    sandbox.exec(f"rm {TEST_FILE}")
    assert detect_tampering(sandbox, GOLD_TESTS) == [TEST_FILE]


# ---------------------------------------------------------------- health gates


def _health_setup(tmp_path, gold_patch: str):
    secrets = SecretStore(tmp_path / "secrets")
    secrets.put_gold("t", gold_patch=gold_patch, gold_tests=GOLD_TESTS)
    return secrets


def _task():
    from evalops.core.models import Task

    return Task(
        task_id="t",
        base_image="python:3.11-slim",
        setup=[],
        test_command="python -m pytest -q",
        workdir="/workspace",
        files={TEST_FILE: TEST_CONTENT},
    )


def test_health_ok_for_healthy_task(tmp_path):
    task = _task()
    recipe = Recipe.from_task(task, baseline_files={TEST_FILE: TEST_CONTENT})
    report = run_task_health(FakeProvider(), task, recipe, _health_setup(tmp_path, GOLD_PATCH))
    assert report.ok, report.render()
    names = [g.name for g in report.gates]
    assert names == ["reproducible_env", "deterministic_baseline", "gold_passes", "empty_fails"]


def test_health_catches_broken_gold(tmp_path):
    task = _task()
    recipe = Recipe.from_task(task, baseline_files={TEST_FILE: TEST_CONTENT})
    report = run_task_health(FakeProvider(), task, recipe, _health_setup(tmp_path, WRONG_PATCH))
    assert not report.ok
    failing = [g.name for g in report.gates if not g.ok]
    assert failing == ["gold_passes"]


def test_health_requires_gold(tmp_path):
    task = _task()
    recipe = Recipe.from_task(task, baseline_files={TEST_FILE: TEST_CONTENT})
    with pytest.raises(ValueError, match="gold"):
        run_task_health(FakeProvider(), task, recipe, SecretStore(tmp_path / "empty"))
