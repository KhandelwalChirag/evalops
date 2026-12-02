"""Docker integration tests — real containers, real git, real patches.

These run only when a Docker daemon is reachable; otherwise they skip. They are
slower than the fake-provider suite (provisioning installs git), which is
itself a finding: image caching is a Phase 5 economics item.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from evalops.core.recipe import Recipe
from evalops.exec.local_docker import DockerProvider


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            timeout=30,
        )
        return proc.returncode == 0
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not docker_available(), reason="docker daemon not available")

WORKDIR = "/workspace"


def basic_recipe(**overrides) -> Recipe:
    defaults = dict(
        recipe_id="docker-basic",
        base_image="python:3.11-slim",
        setup=[],
        test_command="true",
        workdir=WORKDIR,
        network=False,
        timeout_seconds=120,
    )
    defaults.update(overrides)
    return Recipe(**defaults)


def git_recipe() -> Recipe:
    return basic_recipe(
        recipe_id="docker-git",
        setup=["apt-get update -qq && apt-get install -y -qq git"],
        network=True,
        timeout_seconds=600,
    )


def test_basic_ops_and_tree_hash_reproducibility():
    provider = DockerProvider()
    assert provider.startup_check() is None

    first = provider.create(basic_recipe(), "agent")
    second = provider.create(basic_recipe(), "compare")
    try:
        assert first.exec("python --version").ok

        first.put_text("a.txt", "hello")
        second.put_text("a.txt", "hello")
        assert first.get_text("a.txt") == "hello"
        assert first.exists("a.txt")
        assert not first.exists("missing.txt")

        # same content -> same canonical fingerprint
        assert first.tree_hash() == second.tree_hash()

        # different content -> different fingerprint
        second.put_text("a.txt", "different")
        assert first.tree_hash() != second.tree_hash()

        # nested writes create parent directories (gold solution trees need this)
        first.put_text("nested/dir/file.txt", "hi")
        assert first.get_text("nested/dir/file.txt") == "hi"

        # no git in this image: patch operations must fail loudly, not guess
        from evalops.exec.base import SandboxError

        with pytest.raises(SandboxError, match="git is not available"):
            first.has_changes()
    finally:
        first.destroy()
        second.destroy()


def test_git_baseline_diff_and_isolated_apply():
    provider = DockerProvider()
    recipe = git_recipe()

    agent = provider.create(recipe, "agent")
    try:
        # provisioning ends with a committed baseline: a fresh workspace is clean
        assert not agent.has_changes()

        assert agent.exec("echo 'hello' > solution.txt").ok
        assert agent.has_changes()
        patch = agent.diff()
        assert "solution.txt" in patch
        assert "+hello" in patch
    finally:
        agent.destroy()

    verifier = provider.create(recipe, "verify")
    try:
        assert not verifier.has_changes()
        verifier.apply_patch(patch)
        assert verifier.has_changes()
        assert verifier.get_text("solution.txt").strip() == "hello"

        check = verifier.exec(
            "python -c \"import sys; sys.exit(0 if open('solution.txt').read().strip()=='hello' else 1)\""
        )
        assert check.ok
    finally:
        verifier.destroy()


def test_patch_mode_derived_git_image_collects_and_reapplies_the_patch():
    """Patch mode on an image without git: the derived layer makes it work.

    run_d4cdf65b8006586d lost a finished trial to INFRA_SANDBOX because
    python:3.12-slim ships no git. The git-capable derived image must let the
    agent sandbox collect a real diff and a fresh verifier sandbox apply it.
    """
    from benchy.execution.harness_image import (
        build_docker_derived_image,
        docker_image_exists,
        docker_image_id,
        docker_image_user,
        prepare_git_image,
    )

    prepared = prepare_git_image(
        base_image="python:3.12-slim",
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: build_docker_derived_image(
            tag, dockerfile, timeout_s=900
        ),
    )
    assert prepared.tag.startswith("benchy-git-")
    assert prepare_git_image(
        base_image="python:3.12-slim",
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: (_ for _ in ()).throw(AssertionError("rebuilt")),
    ).cache_hit is True

    provider = DockerProvider()
    agent = provider.create(
        basic_recipe(recipe_id="docker-git-image", base_image=prepared.tag, network=False),
        "agent",
    )
    try:
        assert agent.has_git is True
        assert not agent.has_changes()
        agent.put_text("notes.txt", "public notes\n")
        patch = agent.diff()
        assert "notes.txt" in patch
        assert "+public notes" in patch
    finally:
        agent.destroy()

    verifier = provider.create(
        basic_recipe(recipe_id="docker-git-image", base_image=prepared.tag, network=False),
        "verifier",
    )
    try:
        assert verifier.has_git is True
        verifier.apply_patch(patch)
        assert verifier.get_text("notes.txt") == "public notes\n"
    finally:
        verifier.destroy()


def test_derived_git_image_preserves_a_non_root_task_user(tmp_path):
    """A task image with ``USER nobody`` must stay non-root after the git layer.

    The post-merge review of PR #40 found the derived image forced
    ``Config.User=root`` on every base image, so patch-mode agents and
    verifiers silently ran as uid 0. The git layer may install as root but must
    hand the container back to the user the task image declares.
    """
    from benchy.execution.harness_image import (
        build_docker_derived_image,
        docker_image_exists,
        docker_image_id,
        docker_image_user,
        prepare_git_image,
    )

    base_tag = "benchy-test-nonroot-base:latest"
    (tmp_path / "Dockerfile").write_text(
        # A realistic non-root task image: the declared user owns its workdir.
        "FROM python:3.12-slim\n"
        "RUN mkdir -p /workspace && chown nobody:nogroup /workspace\n"
        "USER nobody\n",
        encoding="utf-8",
    )
    built = subprocess.run(
        ["docker", "build", "-q", "-t", base_tag, str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert built.returncode == 0, (built.stdout + built.stderr)[-2000:]

    base_user = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Config.User}}", base_tag],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert base_user.stdout.strip() == "nobody"
    base_uid = subprocess.run(
        ["docker", "run", "--rm", "--network", "none", base_tag, "id", "-u"],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert base_uid.stdout.strip() == "65534", base_uid.stderr

    prepared = prepare_git_image(
        base_image=base_tag,
        image_id=docker_image_id,
        image_user=docker_image_user,
        image_exists=docker_image_exists,
        build=lambda tag, dockerfile: build_docker_derived_image(
            tag, dockerfile, timeout_s=900
        ),
    )
    assert prepared.exec_user == "nobody"
    assert prepared.to_dict()["exec_user"] == "nobody"

    derived_user = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Config.User}}", prepared.tag],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert derived_user.stdout.strip() == "nobody", derived_user.stdout

    # Git must also work as that user: this is exactly what patch collection
    # (git diff) and patch application (git apply) do inside the sandbox.
    run = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            prepared.tag,
            "sh",
            "-lc",
            'set -e; test "$(id -u)" = 65534; git --version >/dev/null; '
            "mkdir -p /tmp/repo && cd /tmp/repo && git init -q && "
            "printf 'hello\\n' > solution.txt && git add solution.txt && "
            "git -c user.name=benchy -c user.email=benchy@example.invalid "
            "commit -qm baseline && "
            "printf 'hello world\\n' > solution.txt && "
            "git diff | grep -q '+hello world'",
        ],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert run.returncode == 0, (run.stdout + run.stderr)[-2000:]

    # End to end: the sandboxes the executor actually creates (agent and
    # verifier) must both report a non-zero uid on a non-root task image.
    provider = DockerProvider()
    for purpose in ("agent", "verifier-1"):
        sandbox = provider.create(
            basic_recipe(
                recipe_id=f"docker-git-image-{purpose}",
                base_image=prepared.tag,
                network=False,
            ),
            purpose,
        )
        try:
            uid_probe = sandbox.exec("id -u")
            assert uid_probe.ok, uid_probe.combined_output()
            assert uid_probe.combined_output().strip() == "65534", (
                purpose,
                uid_probe.combined_output(),
            )
        finally:
            sandbox.destroy()


def test_verifier_container_is_kernel_network_less():
    """A verifier policy wins over recipe.network: only loopback exists."""
    from benchy.network_policy import build_policy

    provider = DockerProvider()
    recipe = basic_recipe(recipe_id="docker-verifier-none", network=True)
    verifier = provider.create(
        recipe, "verifier-1", network_policy=build_policy("verifier-1")
    )
    try:
        interfaces = set(verifier.exec("ls /sys/class/net").combined_output().split())
        assert interfaces == {"lo"}, interfaces
        probe = verifier.exec(
            "python -c \"import socket; socket.create_connection(('1.1.1.1', 80), 2)\""
        )
        assert not probe.ok
    finally:
        verifier.destroy()


def test_agent_commits_do_not_hide_the_work():
    """mini-swe-agent v2 commits its own changes; the patch must still find them.

    Diffing against HEAD made a completed task look like an empty patch — a
    harness-shaped hole in the measurement.
    """
    provider = DockerProvider()
    agent = provider.create(git_recipe(), "agent")
    try:
        assert agent.exec("echo 'hello' > solution.txt").ok
        commit = agent.exec(
            "git add -A && git -c user.email=agent@local -c user.name=agent commit -q -m 'agent work'"
        )
        assert commit.ok, commit.combined_output()

        assert agent.has_changes()
        patch = agent.diff()
        assert "solution.txt" in patch
        assert "+hello" in patch
    finally:
        agent.destroy()


def test_copy_out_preserves_nested_declared_paths(tmp_path):
    """Artifact staging must mirror the declared absolute path, not the basename."""
    provider = DockerProvider()
    sandbox = provider.create(basic_recipe(), "agent")
    try:
        sandbox.exec("mkdir -p /workspace/app && echo hello > /workspace/app/x.txt")
        staging = tmp_path / "staging"
        copied = sandbox.copy_out("/workspace/app/", str(staging))
        assert "workspace/app/x.txt" in copied
        assert (staging / "workspace" / "app" / "x.txt").read_text().strip() == "hello"
    finally:
        sandbox.destroy()


def test_seeded_workspace_reaches_agent_and_verifier(tmp_path):
    """Patch-mode tasks start from `task.files`; a patch must apply on the same tree."""
    provider = DockerProvider()
    recipe = git_recipe()
    recipe.seed_files = {"pkg/mod.py": "VALUE = 1\n"}

    agent = provider.create(recipe, "agent")
    try:
        assert agent.get_text("pkg/mod.py") == "VALUE = 1\n"
        assert agent.exec("echo 'VALUE = 2' > pkg/mod.py").ok
        patch = agent.diff()
    finally:
        agent.destroy()

    verifier = provider.create(recipe, "verify")
    try:
        verifier.apply_patch(patch)
        assert verifier.get_text("pkg/mod.py") == "VALUE = 2\n"
    finally:
        verifier.destroy()


def test_fsdiff_gold_applies_on_docker(tmp_path):
    """One patch format for every provider.

    A local task's gold file is an `fsdiff/1` tree diff. It used to apply on
    the fake provider only, so a suite worked offline and broke on Docker.
    """
    provider = DockerProvider()
    sandbox = provider.create(basic_recipe(), "verify")
    try:
        patch = json.dumps({"format": "fsdiff/1", "changes": {"solution.txt": "hello"}})
        sandbox.apply_patch(patch)
        assert sandbox.get_text("solution.txt") == "hello"
    finally:
        sandbox.destroy()


def test_apply_patch_rejects_garbage():
    provider = DockerProvider()
    sandbox = provider.create(git_recipe(), "verify")
    try:
        with pytest.raises(Exception):
            sandbox.apply_patch("this is not a patch")
    finally:
        sandbox.destroy()
