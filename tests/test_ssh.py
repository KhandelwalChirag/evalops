"""SSH execution provider tests — mock-based, no SSH server required."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult
from evalops.exec.ssh import SSHProvider, SSHSandbox, _run_ssh, _ssh_args, _scp_args


# ------------------------------------------------------------------- helpers


def _make_recipe(**overrides) -> Recipe:
    defaults = dict(
        recipe_id="ssh-test",
        base_image="ubuntu:24.04",
        setup=[],
        test_command="true",
        workdir="/workspace",
        network=False,
        timeout_seconds=300,
        manage_git=False,
    )
    defaults.update(overrides)
    return Recipe(**defaults)


def _fake_ssh_result(exit_code=0, stdout="", stderr=""):
    return ExecResult(exit_code, stdout, stderr, 0.0)


# ------------------------------------------------------------------- argument building


def test_ssh_args_include_key_and_options():
    args = _ssh_args("example.com", "root", 2222, "/path/to/key")
    assert "-i" in args
    assert "/path/to/key" in args
    assert "-o" in args
    assert "BatchMode=yes" in args
    assert "-p" in args
    assert "2222" in args
    assert "root@example.com" in args


def test_scp_args_include_port_flag():
    args = _scp_args("example.com", "root", 2222, None, recursive=True)
    assert "-P" in args
    assert "2222" in args
    assert "-r" in args


# ------------------------------------------------------------------- provider configuration


def test_ssh_provider_from_env(monkeypatch):
    monkeypatch.setenv("EVALOPS_SSH_HOST", "example.com")
    monkeypatch.setenv("EVALOPS_SSH_USER", "root")
    monkeypatch.setenv("EVALOPS_SSH_PORT", "2222")
    monkeypatch.setenv("EVALOPS_SSH_KEY_FILE", "/home/user/.ssh/id_rsa")
    monkeypatch.setenv("EVALOPS_SSH_WORKDIR", "/tmp/evalops")

    provider = SSHProvider()
    assert provider.host == "example.com"
    assert provider.user == "root"
    assert provider.port == 2222
    assert provider.key_file == "/home/user/.ssh/id_rsa"
    assert provider.workdir == "/tmp/evalops"


def test_ssh_provider_defaults(monkeypatch):
    monkeypatch.setenv("EVALOPS_SSH_HOST", "example.com")
    monkeypatch.setenv("EVALOPS_SSH_USER", "root")
    provider = SSHProvider()
    assert provider.port == 22
    assert provider.key_file is None
    assert provider.workdir == "/tmp/evalops"


def test_startup_check_requires_host():
    provider = SSHProvider(host="", user="root")
    assert provider.startup_check() == "EVALOPS_SSH_HOST is not set"


def test_startup_check_requires_user():
    provider = SSHProvider(host="example.com", user="")
    assert provider.startup_check() == "EVALOPS_SSH_USER is not set"


# ------------------------------------------------------------------- sandbox operations (mocked)


def _patch_run_ssh(monkeypatch, results):
    """Patch _run_ssh to return results from a list, in order."""
    iterator = iter(results)

    def fake_run_ssh(*args, **kwargs):
        return next(iterator)

    def fake_run(*args, **kwargs):
        return next(iterator)

    monkeypatch.setattr("evalops.exec.ssh._run_ssh", fake_run_ssh)
    monkeypatch.setattr("evalops.exec.ssh._run", fake_run)


def test_ssh_sandbox_exec(monkeypatch, tmp_path):
    _patch_run_ssh(
        monkeypatch,
        [_fake_ssh_result(0, "hello world\n")],
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-1",
        workdir="/tmp/evalops/test-1",
    )
    result = sandbox.exec("echo hello world", timeout=30)
    assert result.ok
    assert result.stdout == "hello world\n"


def test_ssh_sandbox_put_text_and_get_text(monkeypatch, tmp_path):
    # put_text: mkdir succeeds, scp succeeds
    # get_text: cat returns content
    _patch_run_ssh(
        monkeypatch,
        [
            _fake_ssh_result(0),   # mkdir
            _fake_ssh_result(0),   # scp put
            _fake_ssh_result(0, "stored content\n"),  # cat get_text
        ],
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-2",
        workdir="/tmp/evalops/test-2",
    )
    sandbox.put_text("hello.txt", "stored content")
    assert sandbox.get_text("hello.txt") == "stored content\n"


def test_ssh_sandbox_exists(monkeypatch):
    _patch_run_ssh(
        monkeypatch,
        [_fake_ssh_result(0), _fake_ssh_result(1)],  # exists true, then false
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-3",
        workdir="/tmp/evalops/test-3",
    )
    assert sandbox.exists("present.txt") is True
    assert sandbox.exists("absent.txt") is False


def test_ssh_sandbox_tree_hash(monkeypatch):
    _patch_run_ssh(
        monkeypatch,
        [_fake_ssh_result(0, "abc123  file1.txt\ndef456  file2.txt\n")],
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-4",
        workdir="/tmp/evalops/test-4",
    )
    h = sandbox.tree_hash()
    assert isinstance(h, str) and len(h) == 64


# ------------------------------------------------------------------- provider startup


def test_startup_check_ssh_unreachable(monkeypatch):
    def fake_run(*args, **kwargs):
        return _fake_ssh_result(255, "", "Connection refused")

    monkeypatch.setattr("evalops.exec.ssh._run_ssh", fake_run)
    provider = SSHProvider(host="example.com", user="root")
    result = provider.startup_check()
    assert result is not None
    assert "SSH unreachable" in result


def test_startup_check_ssh_ok(monkeypatch):
    def fake_run_ssh(*args, **kwargs):
        # args = (host, user, port, key_file, command, timeout)
        command = args[4] if len(args) > 4 else kwargs.get("command", "")
        if "echo ssh-ok" in command:
            return _fake_ssh_result(0, "ssh-ok\n")
        if "command -v" in command:
            tool = command.split("command -v ")[-1].strip()
            return _fake_ssh_result(0, f"/usr/bin/{tool}\n")
        return _fake_ssh_result(0)

    monkeypatch.setattr("evalops.exec.ssh._run_ssh", fake_run_ssh)
    provider = SSHProvider(host="example.com", user="root")
    assert provider.startup_check() is None


# ------------------------------------------------------------------- provider create (mocked)


def test_ssh_provider_create_creates_workdir_and_runs_setup(monkeypatch):
    _patch_run_ssh(
        monkeypatch,
        [
            _fake_ssh_result(0),   # mkdir
            _fake_ssh_result(0),   # setup step (pip install pytest)
            _fake_ssh_result(0),   # command -v git
            _fake_ssh_result(0, "abc123\n"),  # git commit + rev-parse
            _fake_ssh_result(0),   # destroy cleanup (rm -rf)
        ],
    )
    recipe = _make_recipe(setup=["pip install pytest"], manage_git=True)
    provider = SSHProvider(host="example.com", user="root")
    sandbox = provider.create(recipe, "agent")
    try:
        assert sandbox.workdir.startswith("/tmp/evalops/evalops-agent-")
        assert sandbox.has_git is True
        assert sandbox.baseline_commit == "abc123"
    finally:
        sandbox.destroy()


def test_ssh_provider_create_without_git(monkeypatch):
    _patch_run_ssh(
        monkeypatch,
        [
            _fake_ssh_result(0),   # mkdir
            _fake_ssh_result(0),   # setup step
            _fake_ssh_result(1),   # command -v git fails (no git)
            _fake_ssh_result(0),   # destroy cleanup (rm -rf)
        ],
    )
    recipe = _make_recipe(setup=["echo hi"], manage_git=True)
    provider = SSHProvider(host="example.com", user="root")
    sandbox = provider.create(recipe, "verify")
    try:
        assert sandbox.has_git is False
        assert sandbox.baseline_commit == ""
    finally:
        sandbox.destroy()


# ------------------------------------------------------------------- destroy


def test_ssh_destroy_is_idempotent(monkeypatch):
    _patch_run_ssh(
        monkeypatch,
        [
            _fake_ssh_result(0),   # rm -rf on destroy
            _fake_ssh_result(0),   # rm -rf on second destroy (no-op)
        ],
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-destroy",
        workdir="/tmp/evalops/test-destroy",
    )
    sandbox.destroy()
    sandbox.destroy()  # should not raise


# ------------------------------------------------------------------- provider registration


def test_ssh_provider_is_registered_in_cli():
    from evalops.cli import _provider
    provider = _provider("ssh")
    assert isinstance(provider, SSHProvider)
    assert provider.name == "ssh"


# ------------------------------------------------------------------- provider contract


def test_ssh_provider_fails_contract_without_host(tmp_path):
    """A provider without a host can't pass startup_check."""
    provider = SSHProvider(host="", user="root")
    result = provider.startup_check()
    assert result is not None
    assert "EVALOPS_SSH_HOST" in result


# ------------------------------------------------------------------- copy_in/copy_out (mocked)


def test_ssh_copy_out_and_in(monkeypatch, tmp_path):
    """scp copy-out and copy-in both succeed without raising."""
    # copy-out: scp succeeds
    # copy-in: mkdir succeeds, scp succeeds
    _patch_run_ssh(
        monkeypatch,
        [
            _fake_ssh_result(0),   # scp copy-out
            _fake_ssh_result(0),   # mkdir for copy-in
            _fake_ssh_result(0),   # scp copy-in
        ],
    )
    sandbox = SSHSandbox(
        host="example.com",
        user="root",
        port=22,
        key_file=None,
        recipe=_make_recipe(),
        sandbox_id="test-copy",
        workdir="/tmp/evalops/test-copy",
    )
    staging = tmp_path / "staging"
    staging.mkdir()

    # copy-out with mocked scp: no files are actually transferred,
    # but the call should not raise.
    copied = sandbox.copy_out("/workspace/out.txt", str(staging))
    assert copied == []

    # copy-in: mocked scp succeeds, call should not raise
    src = tmp_path / "input.txt"
    src.write_text("input data")
    sandbox.copy_in("/workspace/input.txt", str(src))
