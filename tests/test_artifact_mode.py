"""Artifact verification (Terminal-Bench mode) — offline tests with the fake provider.

These tests exercise the mode's plumbing without Docker. The real end-to-end
proof against a Terminal-Bench task runs via `evalops tb-health` where Docker is
available.
"""

from __future__ import annotations

import pytest

from evalops.adapters.fake import FakeAdapter
from evalops.core.models import FailureClass, RunConfig, Task, Verdict
from evalops.core.recipe import Recipe
from evalops.core.secretstore import SecretStore
from evalops.exec.fake import FakeProvider
from evalops.health.gates import run_task_health
from evalops.orchestrator.artifact_verify import run_artifact_verifier, verifier_recipe_for
from evalops.orchestrator.run import RunOrchestrator

VERIFY_TEST = "def test_out():\n    assert open('out.txt').read().strip() == 'hello'\n"

TASK_VERIFICATION = {
    "mode": "artifact",
    "copy_paths": ["/workspace/out.txt"],
    "verify_command": "python -m pytest -q",
    "verdict_file": "",
    "verifier": {"baseline_files": {"test_out.py": VERIFY_TEST}, "workdir": "/workspace"},
}


def artifact_task(task_id: str = "artifact-task") -> Task:
    return Task(
        task_id=task_id,
        benchmark="test",
        instruction="write hello to out.txt",
        base_image="python:3.11-slim",
        setup=[],
        test_command="",
        workdir="/workspace",
        network=False,
        verification=dict(TASK_VERIFICATION),
    )


def agent_recipe() -> Recipe:
    return Recipe(
        recipe_id="artifact-agent",
        base_image="python:3.11-slim",
        setup=[],
        test_command="",
        workdir="/workspace",
        network=False,
        metadata={"task_id": "artifact-task"},
        manage_git=False,
    )


# ------------------------------------------------------------------ copy semantics


def test_copy_out_and_in_roundtrip():
    provider = FakeProvider()
    source = provider.create(agent_recipe(), "agent")
    source.put_text("out.txt", "hello\n")

    import tempfile

    with tempfile.TemporaryDirectory() as staging:
        copied = source.copy_out("/workspace/out.txt", staging)
        assert copied == ["workspace/out.txt"]

        verifier = provider.create(agent_recipe(), "verify")
        verifier.copy_in("/workspace/out.txt", f"{staging}/workspace/out.txt")
        assert verifier.get_text("out.txt") == "hello\n"


# --------------------------------------------------------------------- verifier


def test_artifact_verifier_pass():
    provider = FakeProvider()
    agent = provider.create(agent_recipe(), "agent")
    agent.put_text("out.txt", "hello\n")
    task = artifact_task()

    outcome = run_artifact_verifier(provider, task, agent)
    assert outcome.verdict == Verdict.PASS
    assert outcome.failure_class == FailureClass.NONE


def test_artifact_verifier_wrong_artifact_fails():
    provider = FakeProvider()
    agent = provider.create(agent_recipe(), "agent")
    agent.put_text("out.txt", "wrong\n")

    outcome = run_artifact_verifier(provider, artifact_task(), agent)
    assert outcome.verdict == Verdict.FAIL
    assert outcome.failure_class == FailureClass.MODEL_FAIL


def test_artifact_verifier_missing_artifact_is_an_agent_failure():
    provider = FakeProvider()
    agent = provider.create(agent_recipe(), "agent")  # produces nothing

    outcome = run_artifact_verifier(provider, artifact_task(), agent)
    assert outcome.verdict == Verdict.FAIL
    assert outcome.failure_class == FailureClass.MODEL_FAIL
    assert not outcome.retryable


def test_nested_artifact_paths_are_staged_at_their_declared_path():
    """`/app/app/` must land at <staging>/app/app, not <staging>/app.

    Real tasks declare nested artifact paths; the Docker provider used to stage
    by basename, so the verifier reported "no declared artifacts" even though
    the gold solution had written them.
    """
    provider = FakeProvider()
    task = artifact_task()
    task.verification = dict(task.verification)
    task.verification["copy_paths"] = ["/workspace/pkg/"]
    task.verification["verifier"] = {
        "baseline_files": {"test_out.py": "def test_out():\n    assert open('pkg/out.txt').read().strip() == 'hello'\n"},
        "workdir": "/workspace",
    }

    agent = provider.create(agent_recipe(), "agent")
    agent.put_text("pkg/out.txt", "hello\n")

    outcome = run_artifact_verifier(provider, task, agent)
    assert outcome.verdict == Verdict.PASS, outcome.output
    assert "workspace/pkg/out.txt" in outcome.copied


def test_verifier_recipe_carries_build_spec():
    task = artifact_task()
    task.verification = {
        "mode": "artifact",
        "copy_paths": ["/app/"],
        "verify_command": "bash /tests/test.sh",
        "verdict_file": "/logs/verifier/reward.txt",
        "verifier": {
            "build_context": "/tmp/tests",
            "dockerfile": "/tmp/tests/Dockerfile",
            "image_tag": "evalops-verify-x",
            "workdir": "/app",
        },
    }
    recipe = verifier_recipe_for(task)
    assert recipe.build_context == "/tmp/tests"
    assert recipe.dockerfile == "/tmp/tests/Dockerfile"
    assert recipe.image_tag == "evalops-verify-x"
    assert recipe.manage_git is False


# ----------------------------------------------------------------------- health


def _secrets_with_script(tmp_path, *, broken: bool = False) -> SecretStore:
    secrets = SecretStore(tmp_path / "secrets")
    # Fake command interpreter: writes out.txt in the task workdir.
    command = "echo 'wrong' > out.txt" if broken else "echo 'hello' > out.txt"
    secrets.put_gold_script("artifact-task", files={}, command=command)
    return secrets


def test_artifact_health_ok(tmp_path):
    report = run_task_health(
        FakeProvider(), artifact_task(), agent_recipe(), _secrets_with_script(tmp_path), gold_runs=1
    )
    assert report.ok, report.render()
    names = [gate.name for gate in report.gates]
    assert names == ["reproducible_env", "deterministic_baseline", "gold_passes", "empty_fails"]


def test_artifact_health_catches_broken_gold(tmp_path):
    report = run_task_health(
        FakeProvider(), artifact_task(), agent_recipe(), _secrets_with_script(tmp_path, broken=True), gold_runs=1
    )
    assert not report.ok
    failing = [gate.name for gate in report.gates if not gate.ok]
    assert "gold_passes" in failing


# -------------------------------------------------------------------- full run


def test_artifact_run_end_to_end(tmp_path):
    task = artifact_task()
    recipe = agent_recipe()
    adapter = FakeAdapter(scripts={"artifact-task": ["echo 'hello' > out.txt"]})
    secrets = _secrets_with_script(tmp_path)

    config = RunConfig(
        run_id="artifact-run",
        tasks=["artifact-task"],
        harness="fake",
        model="fake-model",
        provider="fake",
        trials_per_task=1,
        budget_usd=5.0,
    )
    result = RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=secrets,
        root_dir=tmp_path / "runs",
        config=config,
        tasks={"artifact-task": task},
        recipes={"artifact-task": recipe},
    ).execute()

    assert result.summary["passed"] == 1
    assert result.summary["scored"] == 1
    assert result.bundle_ok
    trial = result.results[0]
    assert trial.verdict == Verdict.PASS
    assert "verifier" in trial.evidence
    assert "artifacts" in trial.evidence
