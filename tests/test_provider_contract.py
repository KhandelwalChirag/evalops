"""Provider conformance contract: the fake provider must pass it, and a broken
provider must fail it."""

from __future__ import annotations

from dataclasses import dataclass

from evalops.exec.base import ExecResult
from evalops.exec.fake import FakeProvider
from evalops.exec.ssh import SSHProvider
from evalops.provider_contract import render_contract, run_contract


@dataclass
class _FakeSshResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.exit_code == 0


def _fake_ssh_result(exit_code=0, stdout="", stderr=""):
    return _FakeSshResult(exit_code, stdout, stderr)


def test_fake_provider_satisfies_the_contract():
    results = run_contract(FakeProvider())
    failed = [r.name for r in results if not r.ok]
    assert not failed, render_contract(results)
    assert len(results) >= 7


def test_a_leaky_provider_fails_the_contract():
    """The contract has teeth: sharing sandboxes must be caught."""
    from evalops.exec.base import ExecutionProvider

    class _LeakyProvider(ExecutionProvider):
        name = "leaky"

        def __init__(self):
            self._sandbox = None

        def startup_check(self):
            return None

        def create(self, recipe, purpose):
            if self._sandbox is None:
                self._sandbox = FakeProvider().create(recipe, purpose)
            return self._sandbox

    results = run_contract(_LeakyProvider())
    failed = [r.name for r in results if not r.ok]
    assert failed, "a provider that shares sandboxes must fail the contract"
    assert "sandbox_is_fresh_per_trial" in failed


def test_ssh_provider_startup_check_ok(monkeypatch):
    """SSH provider with valid host and tools passes startup_check."""
    from evalops.exec.ssh import SSHProvider

    def fake_run(*args, **kwargs):
        cmd = args[4] if len(args) > 4 else kwargs.get("command", "")
        if "echo ssh-ok" in cmd:
            return _fake_ssh_result(0, "ssh-ok\n")
        if "command -v" in cmd:
            tool = cmd.split("command -v ")[-1].strip()
            return _fake_ssh_result(0, f"/usr/bin/{tool}\n")
        return _fake_ssh_result(0)

    monkeypatch.setattr("evalops.exec.ssh._run_ssh", fake_run)
    provider = SSHProvider(host="example.com", user="root")
    assert provider.startup_check() is None


def test_ssh_provider_startup_check_no_host():
    """SSH provider without host fails startup_check."""
    from evalops.exec.ssh import SSHProvider

    provider = SSHProvider(host="", user="root")
    result = provider.startup_check()
    assert result is not None
    assert "EVALOPS_SSH_HOST" in result


def test_ssh_provider_is_registered_in_cli():
    from evalops.cli import _provider
    provider = _provider("ssh")
    assert isinstance(provider, SSHProvider)
    assert provider.name == "ssh"
