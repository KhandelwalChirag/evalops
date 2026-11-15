"""Contracts for the real harness E2E matrix.

These are offline tests: no Docker daemon, no model provider, no package
install. The live matrix itself is bounded and runs in the nightly CI job; these
tests keep the runner honest even when that job cannot run.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = ROOT / "scripts" / "harness_matrix.py"
FIXTURE_ROOT = ROOT / "benchy" / "fixtures" / "harness_matrix"


def _load_runner():
    spec = importlib.util.spec_from_file_location("harness_matrix_runner", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def runner():
    return _load_runner()


def _events(*kinds: str) -> list[dict]:
    return [{"kind": kind, "data": {}} for kind in kinds]


def _preinstalled(image: str = "benchy-harness-mini-swe-agent-deadbeef") -> dict:
    return {
        "kind": "harness.preinstalled",
        "data": {"image": image, "base_image": "python:3.12-slim", "cache_hit": False},
    }


def _trial(*, verdict: str = "PASS", excluded: bool = False, failure: str = "NONE") -> dict:
    return {
        "trial_id": "trial_matrix",
        "state": "VERDICT",
        "verdict": verdict,
        "failure_class": failure,
        "excluded": excluded,
        "exclude_reason": "HARNESS_CRASH: boom" if excluded else "",
        "verification": {"repeats": [{"output": "FAIL missing greeting.txt"}]},
    }


def _evaluate(runner, **overrides):
    kwargs = {
        "run_status": "COMPLETED",
        "trials": [_trial()],
        "bundle": {"path": "/tmp/bundle", "verified": True},
        "events": [_preinstalled()],
        "assertions": {
            "derived_image": True,
            "base_has_git": False,
            "derived_has_git": False,
        },
        "base_has_git": False,
        "derived_has_git": False,
    }
    kwargs.update(overrides)
    return runner.evaluate_cell(**kwargs)


# -- matrix definition -------------------------------------------------------


def test_matrix_covers_the_ticket_and_every_install_is_pinned(runner):
    cells = runner.cells()
    by_id = {cell.id: cell for cell in cells}
    assert set(by_id) == {
        "mini-swe-agent-no-git",
        "aider-git-tag-install",
        "opencode-npm-pin",
    }

    mini = by_id["mini-swe-agent-no-git"]
    assert mini.base_image == "python:3.12-slim"
    assert mini.assertions["base_has_git"] is False
    assert "mini-swe-agent==2.4.6" not in mini.install_command()  # source pin resolves
    assert mini.metadata["install_pin"]["kind"] == "source-commit"

    aider = by_id["aider-git-tag-install"]
    assert "aider-chat==0.86.2" in aider.install_command()
    assert aider.base_image == "python:3.11"

    opencode = by_id["opencode-npm-pin"]
    assert "opencode-ai@1.19.5" in opencode.install_command()
    assert "opencode-linux-x64@1.19.5" in opencode.install_command()
    assert opencode.base_image == "node:22-slim"

    for cell in cells:
        commands = json.dumps(
            {"install": cell.install, "entrypoint": cell.entrypoint}
        ).lower()
        assert "latest" not in commands, cell.id
        assert cell.version in json.dumps(cell.to_dict()).lower()
        assert cell.entrypoint.get("command_template")


def test_every_cell_has_a_fixture_task_with_a_real_verifier(runner):
    suite = json.loads((FIXTURE_ROOT / "suite.json").read_text())
    task_files = {path.name: json.loads(path.read_text()) for path in FIXTURE_ROOT.glob("*.json")}
    task_ids = {task["task_id"] for name, task in task_files.items() if name != "suite.json"}
    for cell in runner.cells():
        assert cell.task_id in task_ids
        task = next(task for task in task_files.values() if task.get("task_id") == cell.task_id)
        assert task["environment"]["base_image"] == cell.base_image
        assert task["verification"]["mode"] == "artifact"
        assert task["verification"]["copy_paths"] == ["/workspace/greeting.txt"]
        assert "verify.sh" in task["secrets"]["verifier_files"]
        assert "BENCHY_TASK_ID=write-greeting" in task["instruction"]
    assert set(suite["tasks"]) == {
        "mini-no-git.json",
        "aider-git.json",
        "opencode-node.json",
    }


def test_plan_reports_explicit_skip_reason_without_docker(runner):
    payload = runner.plan_matrix(
        runner.cells(), docker_ok=False, docker_reason="docker daemon is not available"
    )
    assert payload["summary"] == {"total": 3, "ready": 0, "skipped": 3}
    for cell in payload["cells"]:
        assert cell["status"] == "skipped"
        assert "docker" in cell["reason"]


def test_plan_marks_a_missing_base_image_for_pull(runner, monkeypatch):
    monkeypatch.setattr(runner, "local_image", lambda _image: False)
    payload = runner.plan_matrix(runner.cells(), docker_ok=True)
    assert payload["summary"] == {"total": 3, "ready": 3, "skipped": 0}
    assert all("will pull" in cell["reason"] for cell in payload["cells"])


def test_cell_selection_is_explicit_and_typos_fail(runner):
    assert [cell.id for cell in runner.select_cells(runner.cells(), [])] == [
        cell.id for cell in runner.cells()
    ]
    chosen = runner.select_cells(runner.cells(), ["opencode-npm-pin"])
    assert [cell.id for cell in chosen] == ["opencode-npm-pin"]
    with pytest.raises(SystemExit):
        runner.select_cells(runner.cells(), ["does-not-exist"])


# -- pass/fail contract ------------------------------------------------------


def test_pass_requires_a_verified_bundle(runner):
    assert _evaluate(runner)[0] == "pass"
    status, reason = _evaluate(runner, bundle={"path": "/tmp/bundle", "verified": False})
    assert status == "fail"
    assert "not verified" in reason
    status, reason = _evaluate(runner, bundle={})
    assert status == "fail"
    assert "no evidence bundle" in reason


def test_failed_or_excluded_trials_are_not_passes(runner):
    status, reason = _evaluate(runner, trials=[_trial(verdict="FAIL", failure="MODEL_FAIL")])
    assert status == "fail"
    assert "MODEL_FAIL" in reason

    status, reason = _evaluate(runner, trials=[_trial(excluded=True, failure="INFRA_ENV")])
    assert status == "fail"
    assert "excluded" in reason


def test_pass_requires_the_derived_image_path(runner):
    status, reason = _evaluate(runner, events=[])
    assert status == "fail"
    assert "harness.preinstalled" in reason

    status, reason = _evaluate(
        runner, events=[_preinstalled("python:3.12-slim")]
    )
    assert status == "fail"
    assert "content-addressed" in reason

    status, reason = _evaluate(
        runner, events=[_preinstalled(), {"kind": "harness.install_fallback", "data": {}}]
    )
    assert status == "fail"
    assert "trial time" in reason


def test_base_image_git_expectation_is_part_of_the_cell(runner):
    status, reason = _evaluate(runner, base_has_git=True)
    assert status == "fail"
    assert "git expectation" in reason
    assert _evaluate(runner, base_has_git=None)[0] == "fail"
    # A cell that does not assert git ignores the probe.
    assert (
        _evaluate(runner, assertions={"derived_image": True}, base_has_git=None)[0]
        == "pass"
    )


def test_derived_image_must_not_silently_gain_git(runner):
    status, reason = _evaluate(runner, derived_has_git=True)
    assert status == "fail"
    assert "derived image git expectation" in reason
    assert _evaluate(runner, derived_has_git=None)[0] == "fail"
    assert _evaluate(runner, derived_has_git=False)[0] == "pass"


def test_non_completed_or_empty_runs_fail(runner):
    assert _evaluate(runner, run_status="FAILED")[0] == "fail"
    status, reason = _evaluate(runner, trials=[])
    assert status == "fail"
    assert "no trials" in reason


# -- CLI / machine-readable output ------------------------------------------


def test_plan_json_is_one_machine_readable_document(runner, monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(runner, "docker_version", lambda timeout_s=10: "")
    output = tmp_path / "matrix.json"
    code = runner.main(["plan", "--json", "--output", str(output)])
    assert code == 0
    document = json.loads(capsys.readouterr().out)
    assert document["kind"] == "benchy.harness-matrix.plan"
    assert document["schema_version"] == 1
    assert document["summary"]["skipped"] == 3
    assert json.loads(output.read_text())["cells"] == document["cells"]


def test_require_pass_is_not_satisfied_by_skips(runner, monkeypatch, capsys):
    monkeypatch.setattr(runner, "docker_version", lambda timeout_s=10: "")
    code = runner.main(["run", "--json", "--require-pass"])
    assert code == 2
    document = json.loads(capsys.readouterr().out)
    assert document["summary"]["real_passes"] == 0
    assert document["summary"]["skipped"] == 3
    assert "not available" in document["cells"][0]["reason"]


# -- harness-image labels ----------------------------------------------------


def test_derived_image_build_sets_ownership_labels(monkeypatch, tmp_path):
    from benchy.execution import harness_image

    calls: list[list[str]] = []

    def fake_docker(*args, timeout=120):
        calls.append(list(args))
        return subprocess.CompletedProcess(["docker", *args], 0, "", "")

    monkeypatch.setattr(harness_image, "_docker", fake_docker)
    install = harness_image.HarnessInstallPlan(
        kind="pypi",
        command="python -m pip install mini-swe-agent==2.4.6",
        package="mini-swe-agent",
        version="2.4.6",
        runtime_check="command -v mini",
    )
    plan = harness_image.HarnessImagePlan(
        tag="benchy-harness-mini-swe-agent-deadbeef",
        base_image="python:3.12-slim",
        base_image_id="sha256:base",
        harness_name="mini-swe-agent",
        harness_version="2.4.6",
        harness_content_hash="c" * 64,
        install=install,
        dockerfile="FROM python:3.12-slim\n",
        cache_key="key",
    )
    context = tmp_path / "context"
    context.mkdir()
    (context / "Dockerfile").write_text(plan.dockerfile)
    harness_image.build_docker_harness_image(plan, context, timeout_s=42)

    argv = calls[0]
    assert argv[:2] == ["build", "-t"]
    assert "benchy-harness-mini-swe-agent-deadbeef" in argv
    labels = [argv[index + 1] for index, item in enumerate(argv) if item == "--label"]
    assert "benchy.managed=true" in labels
    assert "benchy.harness-image=true" in labels
    assert argv[argv.index("-f") + 1] == str(context / "Dockerfile")
