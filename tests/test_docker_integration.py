"""Docker integration tests — real containers, real git, real patches.

These run only when a Docker daemon is reachable; otherwise they skip. They are
slower than the fake-provider suite (provisioning installs git), which is
itself a finding: image caching is a Phase 5 economics item.
"""

from __future__ import annotations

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


def test_apply_patch_rejects_garbage():
    provider = DockerProvider()
    sandbox = provider.create(git_recipe(), "verify")
    try:
        with pytest.raises(Exception):
            sandbox.apply_patch("this is not a patch")
    finally:
        sandbox.destroy()
