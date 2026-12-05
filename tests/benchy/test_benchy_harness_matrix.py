"""Contracts for the real harness E2E matrix.

Most of this file is offline: no model provider, no package install, no Docker
daemon. The live matrix itself is bounded and runs in the nightly CI job; these
tests keep the runner honest even when that job cannot run.

One test needs a Docker daemon: ``test_harness_images_build_from_the_emitted_dockerfile``
runs a real ``docker build`` of the emitted mini-swe-agent Dockerfile against a
hermetic stub index, so a broken RUN payload fails this suite instead of only
surfacing as an INFRA_ENV exclusion in the nightly matrix. On a host with no
daemon that one test skips with a reason naming the missing prerequisite (and a
warning in the summary, because ``-q`` otherwise shows it only as a skipped
count); ``BENCHY_REQUIRE_DOCKER=1`` turns the missing daemon into a failure for
a gate that must not accept a silent skip.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import uuid
import warnings
import zipfile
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


def test_opencode_config_resolves_any_model_id_not_just_the_fixture(runner):
    """The emitted provider config must be model-agnostic.

    ``OPENCODE_CONFIG_CONTENT`` is substituted per trial by
    ``benchy.executor._substitute``. If it hardcodes ``fixture-model``, opencode
    cannot resolve a real ``--model`` ref and exits 1 before a single gateway
    call (run_8c9e268d8060d5bd), so the frozen matrix harness is unusable for
    any non-fixture model.
    """
    from benchy.executor import _substitute

    cell = next(item for item in runner.cells() if item.id == "opencode-npm-pin")
    raw = cell.manifest()["entrypoint"]["env"]["OPENCODE_CONFIG_CONTENT"]
    assert "{model}" in raw
    assert "fixture-model" not in raw

    def render(model_id: str) -> dict:
        return json.loads(
            _substitute(
                raw,
                {
                    "model": model_id,
                    "base_url": "http://127.0.0.1:8788/v1",
                    "api_key": "benchy-gateway",
                },
            )
        )

    real_id = "nvidia/nemotron-3-ultra-550b-a55b"
    config = render(real_id)
    models = config["provider"]["benchy"]["models"]
    assert list(models) == [real_id]
    assert models[real_id] == {"name": real_id, "tool_call": True}
    assert config["model"] == f"benchy/{real_id}"
    assert config["provider"]["benchy"]["options"] == {
        "baseURL": "http://127.0.0.1:8788/v1",
        "apiKey": "benchy-gateway",
    }

    # The nightly matrix still runs the fixture model through the same record;
    # substituting it must reproduce the config that cell has always used.
    fixture = render("fixture-model")
    assert fixture["model"] == "benchy/fixture-model"
    assert fixture["provider"]["benchy"]["models"] == {
        "fixture-model": {"name": "fixture-model", "tool_call": True}
    }


def test_cell_selection_is_explicit_and_typos_fail(runner):
    assert [cell.id for cell in runner.select_cells(runner.cells(), [])] == [
        cell.id for cell in runner.cells()
    ]
    chosen = runner.select_cells(runner.cells(), ["opencode-npm-pin"])
    assert [cell.id for cell in chosen] == ["opencode-npm-pin"]
    with pytest.raises(SystemExit):
        runner.select_cells(runner.cells(), ["does-not-exist"])


# -- ladder budget -----------------------------------------------------------


def test_ladder_cell_raises_the_agent_budget_above_the_prompt_workflow(runner):
    cells = {cell.id: cell for cell in runner.ladder_cells()}
    assert set(cells) == {"ladder-mini-swe-agent"}
    cell = cells["ladder-mini-swe-agent"]
    smoke = next(item for item in runner.cells() if item.id == "mini-swe-agent-no-git")

    # The pinned harness is identical; only the agent budget changes.
    assert cell.harness == smoke.harness
    assert cell.version == smoke.version
    assert cell.install == smoke.install
    assert cell.entrypoint["command_template"] == smoke.entrypoint["command_template"]
    assert cell.entrypoint["env"] == smoke.entrypoint["env"]
    assert cell.headless == smoke.headless
    assert cell.assertions == smoke.assertions
    assert cell.task_id == smoke.task_id

    # mini-swe-agent 2.4.6's mini.yaml prescribes six workflow steps; the smoke
    # cell's 4-step ceiling cannot finish it and would score MODEL_FAIL for the
    # budget instead of for the model.
    assert smoke.capabilities["max_steps"] == 4
    assert cell.capabilities["max_steps"] >= 20
    assert cell.capabilities["timeout_s"] >= 900
    assert cell.entrypoint["timeout_s"] == cell.capabilities["timeout_s"]
    assert "{max_steps}" in cell.entrypoint["command_template"]
    assert cell.record_id() == "harn_ladder_mini-swe-agent-2.4.6"


def test_register_freezes_the_declared_manifest_and_is_idempotent(runner, tmp_path):
    cell = runner.ladder_cells()[0]
    home = tmp_path / "home"

    first = runner.register_cells([cell], home=home)
    assert [item["status"] for item in first["cells"]] == ["created"]
    assert first["cells"][0]["harness_id"] == cell.record_id()

    record = _read_harness(home, cell.record_id())
    from benchy.states import ManifestStatus

    assert record.status is ManifestStatus.FROZEN
    assert record.content_hash == first["cells"][0]["content_hash"]
    assert record.manifest["capabilities"] == {"timeout_s": 900, "max_steps": 20}
    assert record.manifest["entrypoint"]["timeout_s"] == 900
    assert record.manifest["install"] == cell.install

    # Same declaration twice must not rewrite the frozen record.
    second = runner.register_cells([cell], home=home)
    assert [item["status"] for item in second["cells"]] == ["unchanged"]
    assert second["cells"][0]["content_hash"] == first["cells"][0]["content_hash"]


def test_register_refuses_to_replace_a_frozen_manifest(runner, tmp_path):
    import dataclasses

    cell = runner.ladder_cells()[0]
    home = tmp_path / "home"
    runner.register_cells([cell], home=home)

    mutated = dataclasses.replace(cell, capabilities={"timeout_s": 900, "max_steps": 21})
    with pytest.raises(SystemExit):
        runner.register_cells([mutated], home=home)

    record = _read_harness(home, cell.record_id())
    assert record.manifest["capabilities"]["max_steps"] == 20


def test_register_cli_defaults_to_the_ladder_cell(runner, tmp_path, capsys):
    output = tmp_path / "register.json"
    code = runner.main(
        ["register", "--json", "--home", str(tmp_path / "home"), "--output", str(output)]
    )
    assert code == 0
    document = json.loads(capsys.readouterr().out)
    assert document["kind"] == "benchy.harness-matrix.register"
    assert [item["harness_id"] for item in document["cells"]] == [
        "harn_ladder_mini-swe-agent-2.4.6"
    ]
    assert json.loads(output.read_text())["cells"] == document["cells"]


def _read_harness(home: Path, harness_id: str):
    from benchy.config import Settings
    from benchy.context import AppContext

    settings = Settings.load(home)
    context = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        return context.store.get_harness(harness_id)
    finally:
        context.close()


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


# -- the emitted Dockerfile must actually build ------------------------------

_DOCKERFILE_INSTRUCTIONS = frozenset(
    {
        "ADD",
        "ARG",
        "CMD",
        "COPY",
        "ENTRYPOINT",
        "ENV",
        "EXPOSE",
        "FROM",
        "HEALTHCHECK",
        "LABEL",
        "MAINTAINER",
        "ONBUILD",
        "RUN",
        "SHELL",
        "STOPSIGNAL",
        "USER",
        "VOLUME",
        "WORKDIR",
    }
)


def _install_for(runner, cell_id: str):
    from benchy.execution import harness_image

    cell = next(cell for cell in runner.cells() if cell.id == cell_id)
    install = harness_image.plan_harness_install(cell.manifest(), source_available=False)
    assert install is not None
    return cell, install


def test_emitted_dockerfile_is_one_instruction_per_line(runner):
    """Docker parses newlines as instruction separators, so a RUN payload that
    embeds a multi-line shell string fails with ``unknown instruction``. That is
    the nightly harness-matrix INFRA_ENV: the launcher source (written by
    ``_pypi_install_command``) used to carry raw newlines inside a quoted
    argument, splitting one RUN into bogus instructions."""
    from benchy.execution import harness_image

    for cell_id in ("mini-swe-agent-no-git", "aider-git-tag-install"):
        cell, install = _install_for(runner, cell_id)
        dockerfile = harness_image.render_harness_dockerfile(cell.base_image, install)
        for number, line in enumerate(dockerfile.splitlines(), start=1):
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            instruction = line.split(None, 1)[0].upper()
            assert instruction in _DOCKERFILE_INSTRUCTIONS, (
                f"{cell_id}: Dockerfile line {number} is not an instruction "
                f"({instruction!r}); docker fails with 'unknown instruction'"
            )


def test_render_rejects_a_multiline_run_payload():
    """The guard turns a would-be docker parse error into an actionable failure."""
    from benchy.execution import harness_image

    install = harness_image.HarnessInstallPlan(kind="pip", command="echo one\necho two")
    with pytest.raises(harness_image.HarnessImageError, match="newline"):
        harness_image.render_harness_dockerfile("python:3.12-slim", install)


_BUILD_TEST_NAME = "test_harness_images_build_from_the_emitted_dockerfile"
_REQUIRE_DOCKER_FLAG = "BENCHY_REQUIRE_DOCKER"


def _require_docker() -> bool:
    return os.environ.get(_REQUIRE_DOCKER_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def _docker_missing_reason() -> str | None:
    """Why the Docker-gated build test cannot run here, or ``None`` when it can."""
    if shutil.which("docker") is None:
        return "the 'docker' executable is not on PATH"
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except Exception as exc:  # noqa: BLE001 - availability probe
        return f"'docker version' could not be executed ({type(exc).__name__}: {exc})"
    if proc.returncode != 0:
        lines = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = f" ({lines[-1]})" if lines else ""
        return f"'docker version' reached no daemon{detail}"
    return None


_DOCKER_MISSING = _docker_missing_reason()

_DOCKER_SKIP_REASON = (
    f"{_BUILD_TEST_NAME} needs a running Docker daemon and none is available: "
    f"{_DOCKER_MISSING}"
    if _DOCKER_MISSING is not None
    else ""
)

if _DOCKER_MISSING is not None:
    # `-q` renders a skip as a bare "1 skipped"; warn so the missing prerequisite
    # is named in the summary even when the reviewer does not pass `-rs`.
    warnings.warn(
        f"SKIPPED {_DOCKER_SKIP_REASON}"
        + ("" if _require_docker() else f"; set {_REQUIRE_DOCKER_FLAG}=1 to make this fatal"),
        pytest.PytestWarning,
        stacklevel=1,
    )


def _write_stub_wheel(directory: Path, name: str, version: str) -> None:
    """A dependency-free wheel so pip installs hermetically from a stub index."""
    module = name.replace("-", "_")
    dist_info = f"{module}-{version}.dist-info"
    with zipfile.ZipFile(directory / f"{module}-{version}-py3-none-any.whl", "w") as wheel:
        wheel.writestr(
            f"{dist_info}/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        wheel.writestr(
            f"{dist_info}/WHEEL",
            "Wheel-Version: 1.0\nGenerator: benchy-stub\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n",
        )
        wheel.writestr(f"{dist_info}/RECORD", "")


@pytest.mark.skipif(
    _DOCKER_MISSING is not None and not _require_docker(), reason=_DOCKER_SKIP_REASON
)
def test_harness_images_build_from_the_emitted_dockerfile(runner, tmp_path):
    """Build the emitted mini-swe-agent Dockerfile against a stub package index.

    Needs a running Docker daemon; without one this test skips with a reason
    naming the daemon as the missing prerequisite.

    No network: pip resolves ``mini-swe-agent==2.4.6`` and ``mcp`` from a local
    find-links directory, so this fails the normal suite whenever the emitted
    RUN payload stops being a valid Dockerfile instruction, instead of only
    surfacing as an INFRA_ENV exclusion in the nightly matrix.
    """
    from benchy.execution import harness_image

    if _DOCKER_MISSING is not None:
        # Only reachable when BENCHY_REQUIRE_DOCKER asked for a hard failure.
        pytest.fail(f"{_REQUIRE_DOCKER_FLAG} is set but this test cannot run: {_DOCKER_MISSING}")

    cell, install = _install_for(runner, "mini-swe-agent-no-git")
    assert install.package == "mini-swe-agent" and install.version == "2.4.6"

    stub = tmp_path / "stub"
    stub.mkdir()
    _write_stub_wheel(stub, "mini-swe-agent", "2.4.6")
    _write_stub_wheel(stub, "mcp", "0.0.1")

    dockerfile = harness_image.render_harness_dockerfile(cell.base_image, install)
    # Redirect pip at the stub index without editing the RUN payload under test.
    assert dockerfile.count("RUN ") == 1
    dockerfile = dockerfile.replace(
        "RUN ",
        "COPY stub /stub\nENV PIP_NO_INDEX=1 PIP_FIND_LINKS=/stub\nRUN ",
        1,
    )
    (tmp_path / "Dockerfile").write_text(dockerfile, encoding="utf-8")

    tag = f"benchy-harness-stub-build-{uuid.uuid4().hex[:10]}"
    try:
        proc = subprocess.run(
            [
                "docker",
                "build",
                "--progress=plain",
                "-t",
                tag,
                "-f",
                str(tmp_path / "Dockerfile"),
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            timeout=900,
        )
        assert proc.returncode == 0, (proc.stdout + proc.stderr)[-4000:]
        installed = subprocess.run(
            ["docker", "run", "--rm", "--entrypoint", "sh", tag, "-c", "command -v mini"],
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert installed.returncode == 0, installed.stderr
        assert installed.stdout.strip() == "/usr/local/bin/mini"
    finally:
        subprocess.run(
            ["docker", "image", "rm", "-f", tag],
            capture_output=True,
            text=True,
            timeout=120,
        )
