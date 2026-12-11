"""Install-matrix gate: Linux/WSL/macOS and Python 3.11-3.13 contracts.

The expensive install (fresh virtualenv, editable install, installed ``benchy``
entry point) runs in the CI install-matrix job via
``scripts/launch/install_matrix.sh``. These tests run everywhere with no
network: they validate the installer's fallbacks, its dry-run is write-free,
and the matrix checker reports each supported platform and Python version.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
INSTALL = ROOT / "install.sh"
MATRIX = ROOT / "scripts" / "launch" / "install_matrix.py"
MATRIX_SH = ROOT / "scripts" / "launch" / "install_matrix.sh"
DOCS = ROOT / "docs" / "LAUNCH-TEST-GATE.md"
GITATTRIBUTES = ROOT / ".gitattributes"


def _run(args: list[str], *, env: dict[str, str] | None = None, cwd: Path = ROOT):
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_install_script_parses_and_declares_every_fallback():
    syntax = _run(["bash", "-n", str(INSTALL)])
    assert syntax.returncode == 0, syntax.stderr
    text = INSTALL.read_text(encoding="utf-8")
    for required in (
        "uv tool install",
        "pipx install",
        "python3 -m venv",
        "benchy doctor",
        "benchy dashboard",
        "benchy up --open",
        "grep -qi microsoft /proc/version",
    ):
        assert required in text, required


def test_install_dry_run_is_write_free(tmp_path: Path):
    home = tmp_path / "home"
    install_dir = tmp_path / "src"
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "BENCHY_INSTALL_DIR": str(install_dir),
            "BENCHY_INSTALL_DRY_RUN": "1",
            "BENCHY_INSTALL_REF": "master",
        }
    )
    result = _run(["bash", str(INSTALL)], env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "Platform:" in output
    assert "Python:" in output
    assert "Dry run: no files were written and no packages were installed." in output
    assert "Would run: benchy doctor" in output
    assert "Would run: benchy up --open" in output
    assert not home.exists(), "dry-run created HOME"
    assert not install_dir.exists(), "dry-run created BENCHY_INSTALL_DIR"


def test_remote_install_dry_run_does_not_clone(tmp_path: Path):
    home = tmp_path / "home"
    install_dir = tmp_path / "remote-src"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = dict(os.environ)
    env.update(
        {
            "HOME": str(home),
            "BENCHY_INSTALL_DIR": str(install_dir),
            "BENCHY_INSTALL_DRY_RUN": "1",
            "BENCHY_INSTALL_REF": "master",
        }
    )
    result = _run(["bash", str(INSTALL)], env=env, cwd=elsewhere)
    assert result.returncode == 0, result.stdout + result.stderr
    output = result.stdout + result.stderr
    assert "Would clone" in output
    assert not home.exists(), "dry-run created HOME"
    assert not install_dir.exists(), "dry-run cloned into BENCHY_INSTALL_DIR"


def test_pyproject_declares_the_supported_python_matrix():
    data = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    project = data["project"]
    assert project["requires-python"] == ">=3.11"
    classifiers = " ".join(project.get("classifiers", []))
    for minor in ("3.11", "3.12", "3.13"):
        assert f"Python :: {minor}" in classifiers, minor
    extras = project.get("optional-dependencies", {})
    assert any("playwright" in item for item in extras.get("e2e", [])), (
        "the e2e extra must install Playwright; CI browser gate depends on it"
    )


def test_install_matrix_check_passes_for_this_host():
    result = _run([sys.executable, str(MATRIX), "--check", "--json"])
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["platform"] in {"linux", "wsl", "macos"}
    assert payload["python"] in {"3.11", "3.12", "3.13"}
    assert payload["checks"]["install_script_parses"] is True
    assert payload["checks"]["install_fallbacks_present"] is True
    assert payload["checks"]["pyproject_supported"] is True
    assert payload["checks"]["checkout_line_endings_lf"] is True


@pytest.mark.parametrize("platform", ["linux", "wsl", "macos"])
def test_install_matrix_contract_covers_every_platform(platform: str):
    result = _run(
        [sys.executable, str(MATRIX), "--check", "--json", "--platform", platform]
    )
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["platform"] == platform
    assert payload["checks"]["platform_supported"] is True


def test_launch_gate_docs_cover_the_matrix():
    text = DOCS.read_text(encoding="utf-8")
    for term in ("Linux", "WSL", "macOS", "3.11", "3.12", "3.13", "install_matrix.sh"):
        assert term in text, term


def test_install_matrix_script_is_executable_and_parses():
    assert MATRIX_SH.exists()
    syntax = _run(["bash", "-n", str(MATRIX_SH)])
    assert syntax.returncode == 0, syntax.stderr


def test_checkout_normalizes_text_to_lf():
    """A Windows checkout (`core.autocrlf=true`) must still materialize LF.

    Without an ``eol=lf`` rule the working tree gets CRLF, ``bash -n
    install.sh`` fails with a syntax error, and 10 launch tests go red for a
    reason unrelated to the change under test.
    """
    assert GITATTRIBUTES.exists(), (
        "missing .gitattributes: Windows checkouts with core.autocrlf=true "
        "materialize CRLF and break the launch gate"
    )
    rules = [
        line.split("#", 1)[0].strip()
        for line in GITATTRIBUTES.read_text(encoding="utf-8").splitlines()
    ]
    rules = [rule for rule in rules if rule]
    assert any(
        rule.split()[0] == "*" and "text=auto" in rule and "eol=lf" in rule
        for rule in rules
    ), rules
    assert any(
        rule.split()[0] == "*.sh" and "eol=lf" in rule for rule in rules
    ), rules


def _load_matrix_module():
    spec = importlib.util.spec_from_file_location("install_matrix_under_test", MATRIX)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_install_matrix_reports_a_crlf_checkout_explicitly(tmp_path: Path, monkeypatch):
    module = _load_matrix_module()
    script = tmp_path / "install.sh"
    script.write_bytes(b"#!/usr/bin/env bash\r\nset -euo pipefail\r\necho hi\r\n")
    monkeypatch.setattr(module, "INSTALL_SCRIPT", script)
    monkeypatch.setattr(module, "INTERPRETER_ROOTS", ())
    payload = module.check(platform_override="linux")
    assert payload["checks"]["checkout_line_endings_lf"] is False
    assert "CRLF checkout detected" in payload["detail"]["line_endings"]
    assert "install.sh" in payload["detail"]["line_endings"]
    assert payload["ok"] is False


# --- the Python floor is a gate, not a banner label ---------------------------
#
# `install.sh` advertised "Requires Python 3.11+" and then printed whatever
# `python3` happened to be, stepping over the violation (t_6a3be972). The uv
# path provisions its own interpreter, so a 3.10 host `python3` is harmless
# there; the pipx and private-virtualenv paths build their environment from a
# host interpreter, so they must refuse before they clone or install anything.
# These tests drive the script with stub interpreters and installers, so no
# Python has to be installed to prove the branch.


def _python_stub(version: str) -> str:
    return (
        'if [ "${1:-}" = "-V" ]; then\n'
        f'  echo "Python {version}"\n'
        "  exit 0\n"
        "fi\n"
        f'echo "stub python {version} cannot run: $*" >&2\n'
        "exit 1"
    )


def _stub_bin(tmp_path: Path, stubs: dict[str, str]) -> Path:
    """A PATH directory of tiny executables standing in for host tools."""
    bin_dir = tmp_path / "stub-bin"
    bin_dir.mkdir()
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text("#!/bin/sh\nset -e\n" + body + "\n", encoding="utf-8")
        path.chmod(0o755)
    return bin_dir


def _env_for(tmp_path: Path, bin_dir: Path, **extra: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(tmp_path / "home"),
            "BENCHY_INSTALL_DIR": str(tmp_path / "src"),
            **extra,
        }
    )
    return env


def test_install_refuses_a_host_python_below_the_stated_floor(tmp_path: Path):
    """A 3.10 `python3` with no uv/pipx is refused, not silently stepped over."""
    bin_dir = _stub_bin(tmp_path, {"python3": _python_stub("3.10.12"), "git": "exit 0"})
    result = _run(["bash", str(INSTALL)], env=_env_for(tmp_path, bin_dir))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "3.10.12" in output, output
    assert "3.11" in output, output
    # Refused up front: it never claimed to be installing or cloning.
    assert "Installing Benchy from this checkout" not in output, output
    assert "Installing with" not in output, output
    assert not (tmp_path / "home").exists(), "the refused install wrote HOME"
    assert not (tmp_path / "src").exists(), "the refused install wrote BENCHY_INSTALL_DIR"


def test_install_dry_run_reports_the_refusal_instead_of_a_plan(tmp_path: Path):
    """A dry run stays write-free and exit-0, but names the refusal honestly."""
    bin_dir = _stub_bin(tmp_path, {"python3": _python_stub("3.10.12"), "git": "exit 0"})
    env = _env_for(tmp_path, bin_dir, BENCHY_INSTALL_DRY_RUN="1")
    result = _run(["bash", str(INSTALL)], env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Would refuse:" in output, output
    assert "3.10.12" in output and "3.11" in output, output
    assert "Would run: benchy doctor" in output, output


def test_install_venv_path_proceeds_when_the_host_python_meets_the_floor(tmp_path: Path):
    """The gate is a floor, not a blanket refusal: 3.12 with no uv/pipx still plans."""
    bin_dir = _stub_bin(tmp_path, {"python3": _python_stub("3.12.5"), "git": "exit 0"})
    env = _env_for(tmp_path, bin_dir, BENCHY_INSTALL_DRY_RUN="1")
    result = _run(["bash", str(INSTALL)], env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Would refuse" not in output, output
    assert "Would create" in output and ".venv" in output, output


def test_install_uv_path_names_uv_as_the_install_interpreter(tmp_path: Path):
    """uv provisions its own interpreter, so a 3.10 host python3 is not a blocker."""
    bin_dir = _stub_bin(
        tmp_path,
        {"python3": _python_stub("3.10.12"), "git": "exit 0", "uv": "exit 0"},
    )
    env = _env_for(tmp_path, bin_dir, BENCHY_INSTALL_DRY_RUN="1")
    result = _run(["bash", str(INSTALL)], env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "System Python: 3.10.12" in output, output
    assert "uv" in output and "3.11" in output, output
    assert "Would run: uv tool install" in output, output


def test_install_pipx_path_checks_pipx_s_own_interpreter(tmp_path: Path):
    """pipx builds venvs from its own default python, so that is the one gated."""
    pipx_py = tmp_path / "python3.12"
    pipx_py.write_text("#!/bin/sh\n" + _python_stub("3.12.5") + "\n", encoding="utf-8")
    pipx_py.chmod(0o755)
    bin_dir = _stub_bin(
        tmp_path,
        {
            "python3": _python_stub("3.10.12"),
            "git": "exit 0",
            "pipx": f'echo "{pipx_py.as_posix()}"',
        },
    )
    env = _env_for(tmp_path, bin_dir, BENCHY_INSTALL_DRY_RUN="1")
    result = _run(["bash", str(INSTALL)], env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "3.12.5" in output, output
    assert "Would run: pipx install" in output, output


def test_install_dry_run_does_not_let_the_pipx_probe_write_home(tmp_path: Path):
    """pipx creates state dirs on first use; asking it must not write the caller's HOME.

    The hosted install-matrix caught this on Linux, where pipx is installed: the
    dry run created $HOME only because the probe ran pipx out of it.
    """
    pipx_py = tmp_path / "python3.12"
    pipx_py.write_text("#!/bin/sh\n" + _python_stub("3.12.5") + "\n", encoding="utf-8")
    pipx_py.chmod(0o755)
    bin_dir = _stub_bin(
        tmp_path,
        {
            "python3": _python_stub("3.12.5"),
            "git": "exit 0",
            "pipx": 'mkdir -p "$HOME/pipx-state"\necho "' + pipx_py.as_posix() + '"',
        },
    )
    env = _env_for(tmp_path, bin_dir, BENCHY_INSTALL_DRY_RUN="1")
    result = _run(["bash", str(INSTALL)], env=env)
    output = result.stdout + result.stderr
    assert result.returncode == 0, output
    assert "Install interpreter: Python 3.12.5" in output, output
    assert not (tmp_path / "home").exists(), "the pipx probe wrote HOME"


def test_install_pipx_path_refuses_a_3_10_pipx_interpreter(tmp_path: Path):
    """A pipx built on 3.10 fails late today; the script must refuse instead."""
    pipx_py = tmp_path / "python3.10"
    pipx_py.write_text("#!/bin/sh\n" + _python_stub("3.10.12") + "\n", encoding="utf-8")
    pipx_py.chmod(0o755)
    bin_dir = _stub_bin(
        tmp_path,
        {
            "python3": _python_stub("3.10.12"),
            "git": "exit 0",
            "pipx": f'echo "{pipx_py.as_posix()}"',
        },
    )
    result = _run(["bash", str(INSTALL)], env=_env_for(tmp_path, bin_dir))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "3.11" in output and "pipx" in output, output
    assert "Installing with pipx" not in output, output
