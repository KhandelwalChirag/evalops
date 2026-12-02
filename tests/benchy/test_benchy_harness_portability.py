"""Harness portability and trial-timeout regression tests.

Docker image builds are exercised through injected callables, so the cache/tag
contract runs in the offline suite. The real ``docker build`` path is covered by
the optional Docker integration suite, not here.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from benchy.domain import Budget, HarnessRecord, TaskDef
from benchy.execution.base import ExecResult, SandboxError
from benchy.execution.harness_image import (
    HarnessImageError,
    exact_pypi_fallback,
    harness_image_tag,
    plan_harness_install,
    prepare_harness_image,
    render_harness_dockerfile,
)
from benchy.executor import TrialExecutor
from benchy.states import ManifestStatus
from benchy.timeouts import resolve_trial_timeout
from evalops.core.recipe import Recipe
from evalops.exec.local_docker import DockerSandbox


def _mini_manifest(version: str = "2.4.6") -> dict:
    return {
        "name": "mini-swe-agent",
        "version": version,
        "source": {
            "repo_url": "https://github.com/SWE-agent/mini-swe-agent",
            "commit": "b" * 40,
            "subdir": ".",
        },
        "install": {
            "kind": "pip",
            "command": (
                f"SETUPTOOLS_SCM_PRETEND_VERSION={version} "
                "python -m pip install --quiet --no-cache-dir "
                "--break-system-packages ."
            ),
            "workdir": "/opt/benchy-harness",
            "timeout_s": 900,
        },
        "entrypoint": {
            "command_template": "mini -t {instruction}",
            "workdir": "/workspace",
            "timeout_s": 900,
        },
        "capabilities": {"timeout_s": 900, "max_steps": 40},
        "metadata": {
            "harness_family": "mini-swe-agent",
            "install_pin": {
                "kind": "source-commit",
                "version": version,
                "source_commit": "b" * 40,
            },
        },
    }


def _record(manifest: dict, content_hash: str = "c" * 64) -> HarnessRecord:
    return HarnessRecord(
        manifest_id="harn_test",
        project_id="proj_test",
        source_id="src_test",
        status=ManifestStatus.FROZEN,
        name=str(manifest["name"]),
        version=str(manifest["version"]),
        content_hash=content_hash,
        manifest=manifest,
    )


def _plan(manifest: dict, *, source_available: bool = True):
    plan = plan_harness_install(manifest, source_available=source_available)
    assert plan is not None
    return plan


def _tag(manifest: dict, *, base_id: str = "sha256:base1", content_hash: str = "c" * 64):
    return harness_image_tag(
        base_image_id=base_id,
        manifest=manifest,
        content_hash=content_hash,
        install=_plan(manifest),
    )


# -- derived image tag / cache ------------------------------------------------


def test_harness_image_tag_is_content_addressed():
    manifest = _mini_manifest()
    first = _tag(manifest)
    assert first == _tag(manifest)
    assert first.startswith("benchy-harness-mini-swe-agent-")
    # Base image content, harness content, and harness version are all keys.
    assert first != _tag(manifest, base_id="sha256:base2")
    assert first != _tag(manifest, content_hash="d" * 64)
    assert first != _tag(_mini_manifest(version="2.5.0"))


def test_mini_source_pin_installs_exact_pypi_release_without_git():
    manifest = _mini_manifest()
    plan = _plan(manifest, source_available=False)
    assert plan.kind == "pypi"
    assert plan.package == "mini-swe-agent"
    assert plan.version == "2.4.6"
    assert plan.needs_source is False
    assert "mini-swe-agent==2.4.6" in plan.command
    assert " mcp" in plan.command
    assert "pip install ." not in plan.command
    # The harness dependency tree must not upgrade the task image's own
    # numpy/scipy: install into a private prefix and launch mini through a
    # wrapper that drops PYTHONPATH before the agent's shell commands.
    assert "--ignore-installed" in plan.command
    assert '--prefix "$PREFIX"' in plan.command
    assert "/usr/local/libexec/benchy-harness" in plan.command
    assert plan.runtime_check == "command -v mini"
    # Even when the source checkout exists, the derived image uses the pinned
    # release so minimal images need no git/compiler.
    assert _plan(manifest, source_available=True).kind == "pypi"


def test_exact_pypi_fallback_is_exact_and_only_for_source_pins():
    manifest = _mini_manifest(version="2.4.6")
    fallback = exact_pypi_fallback(manifest)
    assert fallback is not None
    assert "mini-swe-agent==2.4.6" in fallback.command
    assert "latest" not in fallback.command
    exact = _mini_manifest()
    exact["metadata"].update(
        {"install_pin": {"kind": "exact-package", "package": "mini-swe-agent", "version": "2.4.6"}}
    )
    assert exact_pypi_fallback(exact) is None


def test_prepare_reuses_existing_derived_image_without_building():
    manifest = _mini_manifest()
    tag = _tag(manifest)
    builds: list[str] = []
    prepared = prepare_harness_image(
        base_image="python:3.11",
        manifest=manifest,
        content_hash="c" * 64,
        source_path=None,
        image_id=lambda _: "sha256:base1",
        image_user=lambda _: "",
        image_exists=lambda candidate: candidate == tag,
        build=lambda plan, context: builds.append(plan.tag),
    )
    assert prepared.preinstalled is True
    assert prepared.cache_hit is True
    assert prepared.tag == tag
    assert builds == []


def test_prepare_builds_once_then_hits_the_cache(tmp_path: Path):
    manifest = _mini_manifest()
    tag = _tag(manifest)
    present: set[str] = set()
    builds: list[Path] = []

    def build(plan, context: Path) -> None:
        assert plan.tag == tag
        assert (context / "Dockerfile").read_text().startswith("FROM python:3.11")
        builds.append(context)
        present.add(plan.tag)

    first = prepare_harness_image(
        base_image="python:3.11",
        manifest=manifest,
        content_hash="c" * 64,
        source_path=None,
        image_id=lambda _: "sha256:base1",
        image_user=lambda _: "",
        image_exists=lambda candidate: candidate in present,
        build=build,
    )
    second = prepare_harness_image(
        base_image="python:3.11",
        manifest=manifest,
        content_hash="c" * 64,
        source_path=None,
        image_id=lambda _: "sha256:base1",
        image_user=lambda _: "",
        image_exists=lambda candidate: candidate in present,
        build=build,
    )
    assert first.preinstalled is True and first.cache_hit is False
    assert second.preinstalled is True and second.cache_hit is True
    assert len(builds) == 1


def test_derived_dockerfile_copies_source_only_for_source_installs():
    mini = _mini_manifest()
    dockerfile = render_harness_dockerfile("python:3.11", _plan(mini))
    assert "COPY harness" not in dockerfile

    aider = _mini_manifest(version="0.86.0")
    aider["name"] = "aider"
    aider["metadata"]["harness_family"] = "aider"
    aider["metadata"]["install_pin"] = {
        "kind": "source-commit",
        "version": "0.86.0",
        "source_commit": "b" * 40,
    }
    source_dockerfile = render_harness_dockerfile("python:3.11", _plan(aider))
    assert "COPY harness /opt/benchy-harness" in source_dockerfile
    assert "MANIFEST.in" in source_dockerfile


def test_harness_image_restores_the_task_image_exec_user():
    """The harness layer installs as root but must not leave the agent there."""
    manifest = _mini_manifest()
    plan = _plan(manifest)
    root_tag = harness_image_tag(
        base_image_id="sha256:base1",
        manifest=manifest,
        content_hash="c" * 64,
        install=plan,
    )
    nonroot_tag = harness_image_tag(
        base_image_id="sha256:base1",
        manifest=manifest,
        content_hash="c" * 64,
        install=plan,
        base_user="nobody",
    )
    # Only a non-root base renders a restore line, so only it changes the tag.
    assert nonroot_tag != root_tag

    root_dockerfile = render_harness_dockerfile("python:3.11", plan)
    assert root_dockerfile.count("USER ") == 1
    assert root_dockerfile.splitlines()[1] == "USER root"
    nonroot_dockerfile = render_harness_dockerfile(
        "python:3.11", plan, base_user="nobody"
    )
    assert nonroot_dockerfile.rstrip().splitlines()[-1] == "USER nobody"
    assert nonroot_dockerfile.splitlines()[1] == "USER root"


def test_prepare_harness_image_restores_and_discloses_the_base_user():
    manifest = _mini_manifest()
    tag = harness_image_tag(
        base_image_id="sha256:base1",
        manifest=manifest,
        content_hash="c" * 64,
        install=_plan(manifest),
        base_user="nobody",
    )
    present: set[str] = set()
    plans = []

    def build(plan, context: Path) -> None:
        assert (context / "Dockerfile").read_text() == plan.dockerfile
        plans.append(plan)
        present.add(plan.tag)

    first = prepare_harness_image(
        base_image="python:3.11",
        manifest=manifest,
        content_hash="c" * 64,
        source_path=None,
        image_id=lambda _: "sha256:base1",
        image_user=lambda _: "nobody",
        image_exists=lambda candidate: candidate in present,
        build=build,
    )
    assert first.tag == tag
    assert first.exec_user == "nobody"
    assert first.to_dict()["exec_user"] == "nobody"
    assert plans[0].dockerfile.rstrip().splitlines()[-1] == "USER nobody"

    cached = prepare_harness_image(
        base_image="python:3.11",
        manifest=manifest,
        content_hash="c" * 64,
        source_path=None,
        image_id=lambda _: "sha256:base1",
        image_user=lambda _: "nobody",
        image_exists=lambda candidate: candidate in present,
        build=lambda plan, context: pytest.fail("cache miss: rebuilt the harness"),
    )
    assert cached.cache_hit is True
    assert cached.exec_user == "nobody"


def test_prepare_harness_image_refuses_an_unknown_base_user():
    manifest = _mini_manifest()
    with pytest.raises(HarnessImageError, match="exec user"):
        prepare_harness_image(
            base_image="python:3.11",
            manifest=manifest,
            content_hash="c" * 64,
            source_path=None,
            image_id=lambda _: "sha256:base1",
            image_user=lambda _: None,
            image_exists=lambda _: False,
            build=lambda plan, context: None,
        )


def test_missing_base_image_is_a_loud_infra_error():
    manifest = _mini_manifest()
    with pytest.raises(HarnessImageError) as excinfo:
        prepare_harness_image(
            base_image="missing:tag",
            manifest=manifest,
            content_hash="c" * 64,
            source_path=None,
            image_id=lambda _: None,
            image_user=lambda _: "",
            image_exists=lambda _: False,
            build=lambda plan, context: None,
        )
    error = excinfo.value
    assert isinstance(error, SandboxError)
    assert "not available locally" in str(error)
    assert "never silently skipped" in str(error)
    assert error.base_image == "missing:tag"


def test_failed_build_is_a_loud_actionable_infra_error():
    manifest = _mini_manifest()
    with pytest.raises(HarnessImageError) as excinfo:
        prepare_harness_image(
            base_image="python:3.11",
            manifest=manifest,
            content_hash="c" * 64,
            source_path=None,
            image_id=lambda _: "sha256:base1",
            image_user=lambda _: "",
            image_exists=lambda _: False,
            build=lambda plan, context: (_ for _ in ()).throw(
                RuntimeError("no space left on device")
            ),
        )
    message = str(excinfo.value)
    assert "harness image build failed" in message
    assert "no space left on device" in message
    assert "will not run without its harness" in message


# -- trial-time install fallback and cached-image skip ------------------------


class _FakeGroup:
    def __init__(self, *, has_git: bool = False):
        self.has_git = has_git
        self.commands: list[str] = []
        self.harness_preinstalled = False
        self.harness_image = ""
        self.harness_image_base = ""
        self.harness_image_cache_hit = False
        self.harness_install: dict = {}

    def exec(self, command: str, *, cwd=None, timeout=0, env=None, **kwargs) -> ExecResult:
        self.commands.append(command)
        if command == "command -v git":
            return ExecResult(exit_code=0 if self.has_git else 1)
        return ExecResult(exit_code=0)


def test_no_git_fallback_still_installs_the_exact_pypi_release():
    group = _FakeGroup(has_git=False)
    executor = TrialExecutor.__new__(TrialExecutor)
    executor._install(
        group,
        _record(_mini_manifest()),
        TaskDef(
            task_id="t",
            benchmark_version_id="bmkv",
            instruction="do it",
            environment={"base_image": "ubuntu:24.04"},
        ),
    )
    install = group.commands[-1]
    assert "mini-swe-agent==2.4.6" in install
    assert " mcp" in install
    assert "pip install ." not in install
    assert "latest" not in install


def test_preinstalled_harness_is_not_installed_again_at_trial_time():
    group = _FakeGroup(has_git=False)
    group.harness_preinstalled = True
    group.harness_image = "benchy-harness-mini-swe-agent-deadbeef"
    executor = TrialExecutor.__new__(TrialExecutor)
    executor._install(
        group,
        _record(_mini_manifest()),
        TaskDef(task_id="t", benchmark_version_id="bmkv", instruction="do it"),
    )
    assert group.commands == []


# -- executor group uses the derived image ------------------------------------


class _FakePolicy:
    enforcement = "modeled"

    def to_dict(self):
        return {"network": "none", "enforcement": self.enforcement}

    def network_mode(self):
        return "none"

    def disclosure(self, driver):
        return "test"


class _FakeHardening:
    def to_dict(self):
        return {}


class _FakeProvider:
    def __init__(self):
        self.recipes = []

    def create(self, recipe, **kwargs):
        self.recipes.append(recipe)
        return object()


def test_group_manager_uses_the_derived_image_and_marks_harness_preinstalled(
    context, monkeypatch
):
    from benchy.execution.factory import GroupManager
    from benchy.execution.harness_image import PreparedHarnessImage

    manager = GroupManager(context.settings, context.store, runtime="docker")
    manager._docker_checked = True
    manager._docker_ok = True
    provider = _FakeProvider()
    monkeypatch.setattr(manager, "_docker", lambda: provider)
    monkeypatch.setattr(manager, "_policy_for", lambda **kwargs: (_FakePolicy(), _FakeHardening()))
    prepared = PreparedHarnessImage(
        tag="benchy-harness-mini-swe-agent-deadbeef",
        base_image="python:3.11",
        base_image_id="sha256:base1",
        preinstalled=True,
        cache_hit=False,
        install={"kind": "pypi"},
    )
    monkeypatch.setattr(manager, "_prepare_harness_image", lambda **kwargs: prepared)

    group = manager.create(
        run_id="run_test",
        trial_id="trial_test",
        purpose="agent",
        recipe_id="rec_test",
        environment={"base_image": "python:3.11", "workdir": "/app"},
        resources={"timeout_s": 42},
        harness_manifest=_mini_manifest(),
        harness_content_hash="c" * 64,
    )
    assert provider.recipes[0].base_image == prepared.tag
    assert group.harness_preinstalled is True
    assert group.harness_image == prepared.tag
    assert group.harness_image_cache_hit is False


# -- timeout resolution -------------------------------------------------------


def _task(resources=None, verification=None, metadata=None) -> TaskDef:
    return TaskDef(
        task_id="t",
        benchmark_version_id="bmkv",
        instruction="do it",
        resources=dict(resources or {}),
        verification=dict(verification or {}),
        metadata=dict(metadata or {}),
    )


def test_task_timeout_beats_manifest_but_is_bounded_by_run_budget():
    manifest = {"capabilities": {"timeout_s": 900}}
    resolved = resolve_trial_timeout(
        task=_task({"timeout_s": 7200}),
        manifest=manifest,
        run_budget_s=3600,
    )
    assert resolved.source == "task"
    assert resolved.requested_s == 7200
    assert resolved.effective_s == 3600
    assert resolved.clamped_by == ("run_budget",)
    assert resolved.task_s == 7200
    assert resolved.manifest_s == 900


def test_manifest_timeout_is_only_the_fallback():
    resolved = resolve_trial_timeout(
        task=_task(),
        manifest={"capabilities": {"timeout_s": 1800}},
        run_budget_s=7200,
    )
    assert resolved.source == "manifest"
    assert resolved.effective_s == 1800


def test_run_override_wins_but_cannot_exceed_the_run_budget():
    resolved = resolve_trial_timeout(
        task=_task({"timeout_s": 300}),
        manifest={"capabilities": {"timeout_s": 900}},
        run_budget_s=3600,
        override_s=1800,
    )
    assert resolved.source == "run_override"
    assert resolved.effective_s == 1800
    assert resolved.override_s == 1800
    # An override larger than the run budget is still clamped.
    bounded = resolve_trial_timeout(
        task=_task({"timeout_s": 300}),
        manifest={"capabilities": {"timeout_s": 900}},
        run_budget_s=600,
        override_s=5000,
    )
    assert bounded.effective_s == 600
    assert "run_budget" in bounded.clamped_by


def test_hard_ceiling_bounds_a_malformed_task_timeout():
    resolved = resolve_trial_timeout(
        task=_task({"timeout_s": 999_999}),
        manifest={"capabilities": {"timeout_s": 900}},
        run_budget_s=999_999,
        ceiling_s=8 * 3600,
    )
    assert resolved.effective_s == 8 * 3600
    assert resolved.clamped_by == ("ceiling",)


def test_terminal_bench_agent_timeout_shape_is_read():
    resolved = resolve_trial_timeout(
        task=_task(verification={"agent": {"timeout_seconds": 1234}}),
        manifest={"capabilities": {"timeout_s": 900}},
        run_budget_s=3600,
    )
    assert resolved.source == "task"
    assert resolved.effective_s == 1234


def test_task_object_timeout_seconds_attribute_is_read():
    class _V1Task:
        timeout_seconds = 2400
        resources: dict = {}

    resolved = resolve_trial_timeout(
        task=_V1Task(),
        manifest={"capabilities": {"timeout_s": 900}},
        run_budget_s=3600,
    )
    assert resolved.source == "task"
    assert resolved.effective_s == 2400


def test_budget_roundtrip_carries_the_override():
    budget = Budget.from_dict({"max_wall_clock_s": 1200, "trial_timeout_s": 600})
    assert budget.trial_timeout_s == 600
    assert budget.to_dict()["trial_timeout_s"] == 600
    assert "trial_timeout_s" not in Budget().to_dict()


def test_cli_accepts_a_per_run_trial_timeout_override():
    from benchy.cli import build_parser

    args = build_parser().parse_args(
        [
            "run",
            "start",
            "--harness",
            "harn_test",
            "--benchmark",
            "bmkv_test",
            "--tasks",
            "task",
            "--model",
            "fixture-model",
            "--trial-timeout",
            "1234",
        ]
    )
    assert args.trial_timeout == 1234


def test_report_discloses_the_effective_timeout(context, run_factory):
    run = run_factory(
        tasks=["write-greeting"],
        budget={"max_usd": 5.0, "max_wall_clock_s": 120},
    )
    context.worker.drain(timeout_s=40)
    trial = context.store.list_trials(run.run_id)[0]
    info = trial.verification["timeout"]
    assert info["effective_s"] == 120
    assert info["source"] == "manifest"
    assert info["run_budget_s"] == 120
    assert "run_budget" in info["clamped_by"]
    events = context.store.list_events(run.run_id)
    assert any(event.kind == "trial.timeout" for event in events)
    report = context.store.get_report(run.run_id)["json"]
    assert report["timeouts"]["run_budget_s"] == 120
    assert report["timeouts"]["trials"][0]["effective_s"] == 120
    assert report["cost_dashboard"]["per_trial"][0]["timeout_s"] == 120


# -- existing binary / permission behavior -----------------------------------


def test_docker_put_bytes_preserves_binary_and_sets_readable_mode(monkeypatch):
    import evalops.exec.local_docker as local_docker

    payload = b"\x00\xffbenchy-binary\x00"
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=None, input_text=None):
        calls.append(list(cmd))
        if cmd[:2] == ["docker", "cp"]:
            assert Path(cmd[2]).read_bytes() == payload
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(local_docker, "_run", fake_run)
    recipe = Recipe(recipe_id="r", base_image="python:3.11", workdir="/workspace")
    sandbox = DockerSandbox("container", recipe, "benchy-test")
    sandbox.put_bytes("/workspace/artifact.bin", payload)

    chmod = [cmd for cmd in calls if "chmod" in " ".join(cmd)]
    assert chmod
    assert "0644" in " ".join(chmod[0])
    assert not sandbox._destroyed


def test_docker_put_bytes_retries_as_root_when_image_user_cannot_mkdir(monkeypatch):
    """Non-root task images still need harness-owned gold at absolute paths.

    risk-scorer-replay runs as `USER nobody`; staging `/solution` failed with
    "Permission denied" before the gold command could start. Parent creation
    (and chmod) must fall back to root exactly once, then continue normally.
    """
    import evalops.exec.local_docker as local_docker

    calls: list[list[str]] = []

    def fake_run(cmd, timeout=None, input_text=None):
        calls.append(list(cmd))
        joined = " ".join(cmd)
        if "mkdir" in joined and "-u" not in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "Permission denied")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(local_docker, "_run", fake_run)
    recipe = Recipe(recipe_id="r", base_image="python:3.11", workdir="/workspace")
    sandbox = DockerSandbox("container", recipe, "benchy-test")
    sandbox.put_bytes("/solution/cli.py", b"print('gold')\n")

    mkdirs = [cmd for cmd in calls if "mkdir" in " ".join(cmd)]
    assert len(mkdirs) == 2
    assert mkdirs[1][:4] == ["docker", "exec", "-u", "0"]
    chmods = [cmd for cmd in calls if "chmod" in " ".join(cmd)]
    assert chmods and "0644" in " ".join(chmods[0])
