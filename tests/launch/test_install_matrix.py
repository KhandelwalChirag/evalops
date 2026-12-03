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
