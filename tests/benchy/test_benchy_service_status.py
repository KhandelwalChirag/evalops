"""`ops/bin/benchy-service status` must name a listener from the wrong checkout.

The documented status path used to warn about a foreign cwd and still exit 0
(or report SETTLED when the foreign tree happened to equal origin/master), so a
`benchy up` started from the shared checkout was invisible unless someone ran
`ss` by hand (t_84f3c7ef). Exit 5 is the contract for "not the service".

The script is Linux-shaped (`ss`, `/proc/<pid>/cwd`), so these cases run on the
gate host and skip on Windows; `ss` is stubbed, the git repos are local, and
nothing touches the network.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.name == "nt" or shutil.which("bash") is None,
    reason="ops/bin/benchy-service status reads /proc and ss (Linux gate host)",
)

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "bin" / "benchy-service"

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "benchy-test",
    "GIT_AUTHOR_EMAIL": "benchy-test@example.invalid",
    "GIT_COMMITTER_NAME": "benchy-test",
    "GIT_COMMITTER_EMAIL": "benchy-test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(*args: str, cwd: Path) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _checkout(tmp_path: Path, name: str) -> Path:
    """A clone whose HEAD equals its own origin/master (a settled checkout)."""
    origin = tmp_path / f"{name}-origin.git"
    origin.mkdir()
    _git("init", "-q", "--bare", str(origin), cwd=tmp_path)
    work = tmp_path / name
    work.mkdir()
    _git("init", "-q", "-b", "master", cwd=work)
    (work / "README.md").write_text(f"{name}\n", encoding="utf-8")
    _git("add", "README.md", cwd=work)
    _git("commit", "-qm", "one", cwd=work)
    _git("remote", "add", "origin", str(origin), cwd=work)
    _git("push", "-q", "origin", "master", cwd=work)
    _git("fetch", "-q", "origin", cwd=work)
    return work.resolve()


@pytest.fixture
def stub_ss(tmp_path: Path):
    """A PATH-injected `ss` that reports one listener whose pid is ours."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    ss = bin_dir / "ss"
    ss.write_text(
        "#!/bin/sh\n"
        'if [ -n "${STUB_PID:-}" ]; then\n'
        '  echo "LISTEN 0 128 127.0.0.1:8787 0.0.0.0:* '
        'users:((\\"python\\",pid=${STUB_PID},fd=6))"\n'
        "fi\n",
        encoding="utf-8",
    )
    ss.chmod(0o755)
    return bin_dir


@pytest.fixture
def listener():
    """A live pid whose cwd is a directory the test chooses."""
    procs: list[subprocess.Popen] = []

    def start(cwd: Path) -> int:
        proc = subprocess.Popen(
            ["sleep", "60"], cwd=str(cwd), stdout=subprocess.DEVNULL
        )
        procs.append(proc)
        # /proc/<pid>/cwd is set at exec time; give the child a moment.
        deadline = time.time() + 5.0
        while time.time() < deadline:
            if os.path.exists(f"/proc/{proc.pid}/cwd"):
                break
            time.sleep(0.02)
        return proc.pid

    yield start
    for proc in procs:
        proc.kill()
        proc.wait(timeout=5)


def _status(service: Path, *, stub_bin: Path, pid: int | None) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        "PATH": f"{stub_bin}:{os.environ.get('PATH', '')}",
        "BENCHY_SERVICE_DIR": str(service),
        "BENCHY_SERVICE_PORT": "8787",
    }
    env.pop("STUB_PID", None)
    if pid is not None:
        env["STUB_PID"] = str(pid)
    return subprocess.run(
        ["bash", str(SCRIPT), "status"],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


def test_a_listener_from_another_checkout_exits_5_and_names_it(
    tmp_path, stub_ss, listener
):
    service = _checkout(tmp_path, "benchy-service")
    foreign = _checkout(tmp_path, "shared-checkout")
    pid = listener(foreign)

    result = _status(service, stub_bin=stub_ss, pid=pid)

    assert result.returncode == 5, result.stdout + result.stderr
    assert "FOREIGN CHECKOUT" in result.stdout
    assert str(foreign) in result.stdout
    # A foreign checkout whose HEAD happens to equal origin/master is still not
    # the service: it must not print SETTLED as its verdict.
    assert "checkout    : SETTLED" not in result.stdout


def test_the_service_checkout_itself_settles(tmp_path, stub_ss, listener):
    service = _checkout(tmp_path, "benchy-service")
    pid = listener(service)

    result = _status(service, stub_bin=stub_ss, pid=pid)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "checkout    : SETTLED" in result.stdout
    assert "FOREIGN CHECKOUT" not in result.stdout


def test_no_listener_is_not_running(tmp_path, stub_ss):
    service = _checkout(tmp_path, "benchy-service")

    result = _status(service, stub_bin=stub_ss, pid=None)

    assert result.returncode == 3, result.stdout + result.stderr
    assert "NOT RUNNING" in result.stdout
