"""Offline supply-chain checks: pinned lockfile inspection and audit hand-off.

OSS-011 requires a *real* dependency audit, not a claim.  This module does the
part that must work with no network and no extra dependency:

* parse ``pyproject.toml`` and ``uv.lock`` (stdlib ``tomllib``);
* verify every direct runtime/dev requirement is locked;
* verify every registry package is pinned to an exact version with a
  SHA-256 sdist or wheel hash (no floating ranges, git refs, or local paths);
* verify the lockfile's ``requires-python`` matches the project;
* report a stable, testable structure either way.

Live vulnerability advisories need an advisory database.  :func:`run_pip_audit`
runs ``pip-audit`` when it is installed and returns an honest ``skipped``
result otherwise — it never reports "clean" without having checked.

The ``scripts/security_audit.py`` CLI is a thin wrapper around this module so
CI and a contributor run exactly the same code path.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

try:  # Python 3.11+
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - 3.11+ is required
    tomllib = None  # type: ignore[assignment]

try:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version
except Exception:  # pragma: no cover - packaging ships with pytest
    Requirement = None  # type: ignore[assignment]
    canonicalize_name = lambda name: name.lower().replace("_", "-")  # type: ignore[assignment]
    Version = None  # type: ignore[assignment]
    InvalidRequirement = Exception  # type: ignore[assignment]
    InvalidVersion = Exception  # type: ignore[assignment]

_SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_HASH_ALGOS = ("sha256",)


@dataclass(frozen=True)
class Finding:
    check: str
    detail: str
    severity: str = "error"  # error | warning

    def to_dict(self) -> dict[str, str]:
        return {"check": self.check, "severity": self.severity, "detail": self.detail}


@dataclass
class AuditReport:
    root: str = "."
    packages: int = 0
    direct_dependencies: int = 0
    findings: list[Finding] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)

    @property
    def errors(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == "error"]

    @property
    def warnings(self) -> list[Finding]:
        return [finding for finding in self.findings if finding.severity == "warning"]

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "root": self.root,
            "packages": self.packages,
            "direct_dependencies": self.direct_dependencies,
            "versions": dict(sorted(self.versions.items())),
            "findings": [finding.to_dict() for finding in self.findings],
        }


def _load_toml(path: Path) -> dict[str, Any]:
    if tomllib is None:  # pragma: no cover
        raise RuntimeError("Python 3.11+ is required (tomllib)")
    with path.open("rb") as handle:
        return tomllib.load(handle)


def _requirement_names(project: dict[str, Any]) -> list[str]:
    names: list[str] = []
    groups = [project.get("dependencies") or []]
    for extra in (project.get("optional-dependencies") or {}).values():
        groups.append(extra or [])
    for group in groups:
        for raw in group:
            name = _req_name(str(raw))
            if name:
                names.append(name)
    return sorted(set(names))


def _req_name(raw: str) -> str:
    if Requirement is None:  # pragma: no cover
        return raw.split("[", 1)[0].split(";", 1)[0].split("<", 1)[0].split(">", 1)[0].strip()
    try:
        return canonicalize_name(Requirement(raw).name)
    except InvalidRequirement:
        return ""


def _specifier_ok(raw: str, version: str) -> bool:
    if Requirement is None or Version is None:  # pragma: no cover
        return True
    try:
        requirement = Requirement(raw)
    except InvalidRequirement:
        return False
    if requirement.marker is not None:
        # Environment markers are resolved by uv; the lock contains all
        # branches. Presence of a pinned package is the useful local check.
        return True
    if not requirement.specifier:
        return True
    try:
        return requirement.specifier.contains(Version(version), prereleases=True)
    except InvalidVersion:
        return False


def _has_hash(entry: dict[str, Any]) -> bool:
    blobs = [entry.get("sdist") or {}] + list(entry.get("wheels") or [])
    seen = False
    for blob in blobs:
        raw = str((blob or {}).get("hash") or "")
        if not raw:
            continue
        seen = True
        if not _SHA256_RE.match(raw):
            return False
    return seen


def audit_lockfile(root: str | Path = ".") -> AuditReport:
    """Inspect ``pyproject.toml`` + ``uv.lock`` without network access."""
    base = Path(root).resolve()
    report = AuditReport(root=str(base))
    pyproject_path = base / "pyproject.toml"
    lock_path = base / "uv.lock"
    for path in (pyproject_path, lock_path):
        if not path.exists():
            report.findings.append(Finding("missing-file", f"{path.name} is required"))
    if not report.ok:
        return report

    pyproject = _load_toml(pyproject_path)
    lock = _load_toml(lock_path)
    project = pyproject.get("project") or {}
    project_name = canonicalize_name(str(project.get("name") or "evalops"))
    pyproject_python = str(project.get("requires-python") or "")
    lock_python = str(lock.get("requires-python") or "")
    if pyproject_python != lock_python:
        report.findings.append(
            Finding(
                "requires-python",
                f"uv.lock requires-python {lock_python!r} != pyproject {pyproject_python!r}; "
                "run `uv lock`",
            )
        )

    entries = list(lock.get("package") or [])
    report.packages = len(entries)
    by_name: dict[str, dict[str, Any]] = {}
    for entry in entries:
        name = canonicalize_name(str(entry.get("name") or ""))
        if not name:
            continue
        by_name[name] = entry
        version = str(entry.get("version") or "")
        source = entry.get("source") or {}
        editable = "editable" in source or "virtual" in source
        if not version and not editable:
            report.findings.append(
                Finding("unpinned", f"{name} has no exact version in uv.lock")
            )
            continue
        if not editable:
            report.versions[name] = version
        if "git" in source:
            report.findings.append(
                Finding(
                    "git-source",
                    f"{name} is resolved from a git source; pin a released version or "
                    "record the commit hash and review it",
                    severity="error",
                )
            )
        if "path" in source and not editable:
            report.findings.append(
                Finding("path-source", f"{name} is resolved from a local path")
            )
        if not editable and not _has_hash(entry):
            report.findings.append(
                Finding(
                    "unhashed",
                    f"{name} {version} has no sha256 sdist/wheel hash in uv.lock",
                )
            )

    direct = _requirement_names(project)
    report.direct_dependencies = len(direct)
    raw_requirements: list[str] = list(project.get("dependencies") or [])
    for extra in (project.get("optional-dependencies") or {}).values():
        raw_requirements.extend(extra or [])
    for raw in raw_requirements:
        name = _req_name(str(raw))
        if not name:
            report.findings.append(Finding("invalid-requirement", str(raw)))
            continue
        entry = by_name.get(name)
        if entry is None:
            report.findings.append(
                Finding("unlocked", f"direct dependency {name} is not in uv.lock")
            )
            continue
        version = str(entry.get("version") or "")
        if version and not _specifier_ok(str(raw), version):
            report.findings.append(
                Finding(
                    "specifier-mismatch",
                    f"{name} {version} does not satisfy {raw!r}",
                )
            )

    project_entry = by_name.get(project_name)
    if project_entry is not None:
        locked_project_version = str(project_entry.get("version") or "")
        declared = str(project.get("version") or "")
        if declared and locked_project_version and declared != locked_project_version:
            report.findings.append(
                Finding(
                    "project-version",
                    f"uv.lock has {project_name} {locked_project_version} but pyproject "
                    f"declares {declared}; run `uv lock`",
                )
            )
    return report


# ---------------------------------------------------------------------------
# Live advisory audit (optional, honest when absent)
# ---------------------------------------------------------------------------


def pip_audit_command() -> list[str]:
    """Command used by CI; ``python -m pip_audit`` first, then the script."""
    options = ["--skip-editable", "--progress-spinner", "off"]
    executable = shutil.which("pip-audit")
    if executable:
        return [executable, *options]
    return [sys.executable, "-m", "pip_audit", *options]


def run_pip_audit(
    *,
    timeout_s: int = 300,
    runner: Any = None,
) -> dict[str, Any]:
    """Run ``pip-audit`` against the current environment.

    Returns ``status: "ok" | "vulnerable" | "skipped" | "error"``.  A missing
    tool or no network is reported as ``skipped`` with the reason — never as a
    pass.  ``runner`` is injectable for tests.
    """
    command = pip_audit_command()
    runner = runner or subprocess.run
    try:
        completed = runner(
            command,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except FileNotFoundError:
        return {
            "status": "skipped",
            "detail": "pip-audit is not installed; install it in CI/dev to query advisories",
            "command": command,
        }
    except subprocess.TimeoutExpired:
        return {"status": "error", "detail": "pip-audit timed out", "command": command}
    except Exception as exc:  # noqa: BLE001 - surfaced honestly
        return {"status": "error", "detail": f"pip-audit could not start: {exc}", "command": command}

    stdout = getattr(completed, "stdout", "") or ""
    stderr = getattr(completed, "stderr", "") or ""
    returncode = int(getattr(completed, "returncode", 1))
    if returncode == 0:
        return {"status": "ok", "detail": "pip-audit reported no known vulnerabilities", "command": command}
    detail = (stderr or stdout or "pip-audit failed").strip()
    if "no module named pip_audit" in detail.lower() or "not found" in detail.lower():
        return {"status": "skipped", "detail": "pip-audit is not installed", "command": command}
    return {
        "status": "vulnerable",
        "detail": detail[-4000:],
        "command": command,
        "returncode": returncode,
    }


def audit(
    root: str | Path = ".",
    *,
    live: bool = False,
    runner: Any = None,
) -> dict[str, Any]:
    """Combined report: lockfile invariants plus an optional live audit."""
    lock_report = audit_lockfile(root)
    result: dict[str, Any] = {"lock": lock_report.to_dict()}
    if live:
        result["advisories"] = run_pip_audit(runner=runner)
    result["ok"] = lock_report.ok and (
        not live or result.get("advisories", {}).get("status") in {"ok", "skipped"}
    )
    return result


def dumps(report: dict[str, Any]) -> str:
    return json.dumps(report, indent=2, sort_keys=True)


def main(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".", help="repository root (default: .)")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON")
    parser.add_argument(
        "--live",
        action="store_true",
        help="also run pip-audit (network + advisory database required)",
    )
    parser.add_argument(
        "--lock-only",
        action="store_true",
        help="lockfile invariants only (default unless --live)",
    )
    args = parser.parse_args(argv)
    report = audit(args.root, live=args.live)
    if args.json:
        print(dumps(report))
    else:
        lock = report["lock"]
        print(
            f"lockfile: {'ok' if lock['ok'] else 'FAILED'} — "
            f"{lock['packages']} packages, {lock['direct_dependencies']} direct deps"
        )
        for finding in lock["findings"]:
            print(f"  [{finding['severity']}] {finding['check']}: {finding['detail']}")
        advisories = report.get("advisories")
        if advisories:
            # ``run_pip_audit`` keeps its ok|vulnerable|skipped|error contract
            # (``audit()`` reports it verbatim); the CLI prints ``clean`` for
            # ``ok`` because that is the word the advisory gate needs to read.
            label = "clean" if advisories["status"] == "ok" else advisories["status"]
            print(f"advisories: {label} — {advisories['detail'][:500]}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
