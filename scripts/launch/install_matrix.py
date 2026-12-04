#!/usr/bin/env python3
"""Validate the supported install matrix for a Benchy checkout.

This is the cheap, deterministic half of the install gate. It checks the host
platform and Python version, validates ``install.sh`` syntax and the presence of
every documented install fallback, and verifies the package metadata still
supports Python 3.11-3.13. The CI install-matrix job runs the expensive half
(create a fresh virtualenv, install the checkout, and execute the installed
``benchy`` entry point) on Linux and macOS for each Python version.

Usage:
    python scripts/launch/install_matrix.py --check [--json]
    python scripts/launch/install_matrix.py --check --platform wsl --json

Exit codes: 0 = every required check passed, 1 = at least one gate failed.

The checker also reports a CRLF checkout (`checkout_line_endings_lf`) before
blaming the script: a Windows checkout with ``core.autocrlf=true`` and no
``.gitattributes`` materializes ``install.sh`` with CRLF, which bash reports as
a syntax error with no hint about the real cause.
"""

from __future__ import annotations

import argparse
import json
import platform
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SUPPORTED_PLATFORMS = ("linux", "wsl", "macos")
SUPPORTED_PYTHONS = ((3, 11), (3, 12), (3, 13))
INSTALL_SCRIPT = ROOT / "install.sh"
PYPROJECT = ROOT / "pyproject.toml"
# Trees whose files bash/sh interpret directly. A CRLF checkout breaks every
# one of them, so report it as a checkout defect instead of a syntax error.
INTERPRETER_ROOTS = (ROOT / "scripts", ROOT / "ops" / "bin")


def detect_platform() -> str:
    """Classify the host. WSL is Linux with a Microsoft kernel marker."""
    if sys.platform == "darwin":
        return "macos"
    if sys.platform.startswith("linux"):
        try:
            version = Path("/proc/version").read_text(encoding="utf-8", errors="replace")
        except OSError:
            version = ""
        if "microsoft" in version.lower():
            return "wsl"
        return "linux"
    return sys.platform


def python_supported(version: tuple[int, int, int]) -> bool:
    major_minor = (version[0], version[1])
    return major_minor in SUPPORTED_PYTHONS


def _run_bash_syntax() -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            ["bash", "-n", str(INSTALL_SCRIPT)],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=ROOT,
        )
    except (OSError, subprocess.SubprocessError) as exc:  # pragma: no cover - host-specific
        return False, f"bash -n could not run: {exc}"
    detail = (proc.stderr or proc.stdout).strip()
    return proc.returncode == 0, detail or "install.sh parses"


def _install_contract() -> tuple[bool, list[str]]:
    text = INSTALL_SCRIPT.read_text(encoding="utf-8")
    required = [
        "uv tool install",
        "pipx install",
        "python3 -m venv",
        "BENCHY_INSTALL_DRY_RUN",
        "benchy doctor",
        "benchy dashboard",
        "benchy up --open",
        "Platform: $PLATFORM",
        "grep -qi microsoft /proc/version",
    ]
    missing = [item for item in required if item not in text]
    return not missing, missing


def _pyproject_contract() -> tuple[bool, dict[str, Any]]:
    try:
        import tomllib
    except ModuleNotFoundError:  # pragma: no cover - Python 3.10 only
        return False, {"error": "tomllib is unavailable (Python 3.11+ required)"}
    data = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))
    project = data.get("project", {})
    requires = str(project.get("requires-python", ""))
    classifiers = project.get("classifiers", [])
    python_classifiers = [item for item in classifiers if "Programming Language :: Python" in item]
    classifiers_ok = all(
        f"3.{minor}" in " ".join(python_classifiers) for minor in (11, 12, 13)
    )
    requires_ok = bool(re.search(r">=\s*3\.11", requires))
    return requires_ok and classifiers_ok, {
        "requires_python": requires,
        "python_classifiers": python_classifiers,
        "requires_ok": requires_ok,
        "classifiers_ok": classifiers_ok,
        "version": project.get("version", ""),
    }


def _docs_contract() -> tuple[bool, list[str]]:
    path = ROOT / "docs" / "LAUNCH-TEST-GATE.md"
    if not path.exists():
        return False, [str(path.relative_to(ROOT))]
    text = path.read_text(encoding="utf-8")
    required = ("3.11", "3.12", "3.13", "Linux", "WSL", "macOS")
    missing = [item for item in required if item not in text]
    return not missing, missing


def _display_path(path: Path) -> str:
    try:
        return str(path.relative_to(ROOT))
    except ValueError:  # tests point INSTALL_SCRIPT at a tmp file
        return str(path)


def _interpreter_paths() -> tuple[Path, ...]:
    """Every file this gate or a sibling gate hands to bash/sh."""
    paths: list[Path] = [INSTALL_SCRIPT]
    for root in INTERPRETER_ROOTS:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if path.is_file() and (root.name == "bin" or path.suffix == ".sh"):
                paths.append(path)
    unique: list[Path] = []
    for path in paths:
        if path not in unique:
            unique.append(path)
    return tuple(unique)


def _checkout_line_endings() -> tuple[bool, str]:
    """Fail loudly on a CRLF checkout instead of a bare ``bash -n`` error."""
    paths = _interpreter_paths()
    offenders: dict[str, int] = {}
    for path in paths:
        if not path.exists():
            continue
        crlf = path.read_bytes().count(b"\r\n")
        if crlf:
            offenders[_display_path(path)] = crlf
    if offenders:
        detail = ", ".join(
            f"{name} ({count} CRLF lines)" for name, count in sorted(offenders.items())
        )
        return False, (
            f"CRLF checkout detected: {detail}. Re-checkout the tree after "
            "'.gitattributes' lands, or create the worktree with "
            "`git -c core.autocrlf=false worktree add`."
        )
    return True, f"{len(paths)} interpreter-read files use LF"


def check(*, platform_override: str = "auto") -> dict[str, Any]:
    actual_platform = detect_platform()
    expected = actual_platform if platform_override == "auto" else platform_override
    version = tuple(sys.version_info[:3])
    python_ok = python_supported(version)
    platform_ok = expected in SUPPORTED_PLATFORMS
    syntax_ok, syntax_detail = _run_bash_syntax()
    contract_ok, missing_contract = _install_contract()
    pyproject_ok, pyproject_detail = _pyproject_contract()
    docs_ok, missing_docs = _docs_contract()
    line_endings_ok, line_endings_detail = _checkout_line_endings()

    checks = {
        "platform_supported": platform_ok,
        "platform_matches_host": platform_override == "auto" or expected == actual_platform,
        "python_supported": python_ok,
        "git_available": _which("git"),
        "bash_available": _which("bash"),
        "checkout_line_endings_lf": line_endings_ok,
        "install_script_parses": syntax_ok,
        "install_fallbacks_present": contract_ok,
        "pyproject_supported": pyproject_ok,
        "launch_gate_docs_present": docs_ok,
    }
    required = ("platform_supported", "python_supported", "git_available",
                "bash_available", "checkout_line_endings_lf", "install_script_parses",
                "install_fallbacks_present", "pyproject_supported",
                "launch_gate_docs_present")
    ok = all(bool(checks[name]) for name in required)
    return {
        "ok": ok,
        "platform": expected,
        "host_platform": actual_platform,
        "platform_override": platform_override != "auto",
        "python": ".".join(str(part) for part in version[:2]),
        "python_full": ".".join(str(part) for part in version),
        "supported_pythons": [".".join(str(part) for part in item) for item in SUPPORTED_PYTHONS],
        "checks": checks,
        "detail": {
            "bash_syntax": syntax_detail,
            "line_endings": line_endings_detail,
            "missing_install_contract": missing_contract,
            "missing_docs_terms": missing_docs,
            "pyproject": pyproject_detail,
        },
    }


def _which(command: str) -> bool:
    from shutil import which

    return which(command) is not None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="run the install-matrix checks")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--platform",
        default="auto",
        choices=("auto",) + SUPPORTED_PLATFORMS,
        help="expected platform; 'wsl' lets Linux CI exercise the WSL contract",
    )
    args = parser.parse_args(argv)
    payload = check(platform_override=args.platform)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = "PASS" if payload["ok"] else "FAIL"
        print(f"install matrix: {status} · {payload['platform']} · Python {payload['python']}")
        for name, value in payload["checks"].items():
            print(f"  [{'pass' if value else 'fail'}] {name}")
        if not payload["ok"]:
            print(json.dumps(payload["detail"], indent=2, sort_keys=True))
    return 0 if payload["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
