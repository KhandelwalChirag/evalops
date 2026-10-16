"""Fake execution provider: the pipeline's test double must be trustworthy."""

from __future__ import annotations

import pytest

from evalops.core.recipe import Recipe
from evalops.exec.base import SandboxError
from evalops.exec.fake import FakeProvider

TEST = "def test_ok():\n    assert open('solution.txt').read().strip() == 'hello'\n"


def make_recipe(**overrides) -> Recipe:
    defaults = dict(
        recipe_id="r1",
        base_image="python:3.11-slim",
        setup=["pip install pytest"],
        test_command="python -m pytest -q",
        workdir="/workspace",
        network=False,
        metadata={"baseline_files": {"test_solution.py": TEST}},
    )
    defaults.update(overrides)
    return Recipe(**defaults)


def test_setup_runs_and_baseline_fails():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    result = sandbox.exec("python -m pytest -q")
    assert result.exit_code == 1
    assert "0 passed, 1 failed" in result.stdout


def test_write_file_and_pass():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    assert sandbox.exec("echo 'hello' > solution.txt").ok
    assert sandbox.exec("python -m pytest -q").ok


def test_diff_apply_roundtrip():
    provider = FakeProvider()
    source = provider.create(make_recipe(), "agent")
    source.exec("echo 'hello' > solution.txt")
    patch = source.diff()
    assert source.has_changes()

    fresh = provider.create(make_recipe(), "verify")
    assert not fresh.has_changes()
    fresh.apply_patch(patch)
    assert fresh.has_changes()
    assert fresh.exec("python -m pytest -q").ok


def test_unchanged_sandbox_has_no_changes_and_empty_diff():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    assert not sandbox.has_changes()
    assert '"changes":{}' in sandbox.diff()


def test_delete_is_captured_in_diff():
    provider = FakeProvider()
    source = provider.create(make_recipe(), "agent")
    source.exec("rm test_solution.py")
    fresh = provider.create(make_recipe(), "verify")
    fresh.apply_patch(source.diff())
    assert not fresh.exists("test_solution.py")


def test_setup_failure_raises_sandbox_error():
    provider = FakeProvider()
    recipe = make_recipe(setup=["rm -rf everything", "this-command-does-not-exist"])
    with pytest.raises(SandboxError):
        provider.create(recipe, "agent")


def test_unsupported_command_fails_loudly():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    result = sandbox.exec("frobnicate --all")
    assert result.exit_code == 127
    assert "unsupported command" in result.stderr


def test_destroyed_sandbox_is_unusable():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "agent")
    sandbox.destroy()
    with pytest.raises(SandboxError):
        sandbox.exec("ls")
    with pytest.raises(SandboxError):
        sandbox.put_text("x", "y")


def test_tree_hash_is_reproducible():
    provider = FakeProvider()
    a = provider.create(make_recipe(), "a")
    b = provider.create(make_recipe(), "b")
    assert a.tree_hash() == b.tree_hash()
    a.put_text("solution.txt", "hello\n")
    assert a.tree_hash() != b.tree_hash()


def test_invalid_patch_rejected():
    provider = FakeProvider()
    sandbox = provider.create(make_recipe(), "verify")
    with pytest.raises(SandboxError):
        sandbox.apply_patch("not a patch at all")
