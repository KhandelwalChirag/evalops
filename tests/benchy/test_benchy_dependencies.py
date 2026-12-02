"""OSS-011: dependency audit and pinned-lockfile regression tests.

Two layers are tested:

* the offline invariants a contributor can check without network — every
  direct dependency is locked, every registry package is pinned and hashed,
  and ``uv lock --check`` reports no drift;
* the advisory hand-off (``pip-audit``) is honest when the tool or network is
  absent: it returns ``skipped``, never a fabricated pass.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from benchy.supply_chain import (
    audit_lockfile,
    main,
    run_pip_audit,
    audit,
)

ROOT = Path(__file__).resolve().parents[2]


def test_lockfile_is_pinned_hashed_and_in_sync_with_pyproject():
    report = audit_lockfile(ROOT)
    assert report.ok, [finding.to_dict() for finding in report.findings]
    assert report.findings == []
    assert report.packages >= 20
    assert report.direct_dependencies >= 4
    for name in ("fastapi", "uvicorn", "pytest", "httpx"):
        assert name in report.versions
        assert report.versions[name][0].isdigit()


def test_lockfile_covers_dev_and_runtime_dependencies():
    report = audit_lockfile(ROOT)
    lock_text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    for name in ("fastapi", "uvicorn", "pytest", "httpx"):
        assert f'name = "{name}"' in lock_text, name
    assert not [f for f in report.findings if f.check == "unlocked"]


def test_uv_lock_check_reports_no_drift():
    uv = shutil.which("uv")
    if not uv:
        pytest.skip("uv is not installed")
    completed = subprocess.run(
        [uv, "lock", "--check", "--offline"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_audit_detects_an_unpinned_unhashed_dependency(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo"
version = "1.0.0"
requires-python = ">=3.11"
dependencies = ["fastapi>=0.110"]
""",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        """
version = 1
requires-python = ">=3.11"

[[package]]
name = "demo"
version = "1.0.0"
source = { editable = "." }

[[package]]
name = "fastapi"
source = { registry = "https://pypi.org/simple" }
""",
        encoding="utf-8",
    )
    report = audit_lockfile(tmp_path)
    checks = {finding.check for finding in report.findings}
    assert report.ok is False
    assert "unpinned" in checks
    assert "unhashed" not in checks  # no version means the unpinned finding owns it


def test_audit_detects_requires_python_drift_and_unlocked_dep(tmp_path):
    (tmp_path / "pyproject.toml").write_text(
        """
[project]
name = "demo"
version = "1.0.0"
requires-python = ">=3.12"
dependencies = ["fastapi>=0.110", "httpx>=0.27"]
""",
        encoding="utf-8",
    )
    (tmp_path / "uv.lock").write_text(
        """
version = 1
requires-python = ">=3.11"

[[package]]
name = "demo"
version = "1.0.0"
source = { editable = "." }

[[package]]
name = "fastapi"
version = "0.1.0"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://example.invalid/fastapi.tar.gz", hash = "sha256:%s" }
""" % ("a" * 64),
        encoding="utf-8",
    )
    report = audit_lockfile(tmp_path)
    checks = {finding.check for finding in report.findings}
    assert "requires-python" in checks
    assert "unlocked" in checks
    assert "specifier-mismatch" in checks


def test_pip_audit_missing_is_skipped_not_a_pass():
    def missing(*args, **kwargs):
        raise FileNotFoundError("pip-audit")

    result = run_pip_audit(runner=missing)
    assert result["status"] == "skipped"
    assert "not installed" in result["detail"]


def test_pip_audit_results_are_reported_verbatim():
    class Completed:
        returncode = 1
        stdout = ""
        stderr = "Found 2 known vulnerabilities"

    result = run_pip_audit(runner=lambda *a, **k: Completed())
    assert result["status"] == "vulnerable"
    assert "2 known vulnerabilities" in result["detail"]

    class Clean:
        returncode = 0
        stdout = "No known vulnerabilities found"
        stderr = ""

    assert run_pip_audit(runner=lambda *a, **k: Clean())["status"] == "ok"


def test_combined_audit_is_ok_only_when_the_lock_is_ok(tmp_path):
    # The real repository is clean; the live audit is not run offline.
    report = audit(ROOT)
    assert report["ok"] is True
    assert report["lock"]["ok"] is True


def test_cli_json_and_exit_codes(capsys):
    assert main(["--root", str(ROOT), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["lock"]["packages"] >= 20


# ---------------------------------------------------------------------------
# GHSA-mf5v-w3w3-f6cg / CVE-2026-126360 — advisory floor for a transitive pin
# ---------------------------------------------------------------------------


def test_locked_opentelemetry_api_is_at_or_above_the_advisory_fix():
    """The lockfile is what `uv run` syncs and what pip-audit then audits.

    ``opentelemetry-api`` is a transitive dependency of ``fastapi``, so the
    floor has to be enforced on the resolved lock, not on a pyproject range.
    1.45.1 is affected by GHSA-mf5v-w3w3-f6cg (ReDoS in
    ``TraceContextTextMapPropagator.extract``); the fix landed in 1.45.2.
    """
    from packaging.version import Version

    report = audit_lockfile(ROOT)
    assert "opentelemetry-api" in report.versions
    locked = Version(report.versions["opentelemetry-api"])
    assert locked >= Version("1.45.2"), (
        f"uv.lock pins opentelemetry-api {locked}, which is vulnerable to "
        "GHSA-mf5v-w3w3-f6cg; run `uv lock --upgrade-package opentelemetry-api`"
    )


def test_cli_labels_a_clean_live_audit_as_clean(monkeypatch, capsys):
    """The pass line operators grep for is `advisories: clean`.

    Only the display label changes: ``run_pip_audit`` keeps its
    ``ok|vulnerable|skipped|error`` contract, which ``audit()`` reports as-is.
    """
    import benchy.supply_chain as supply_chain

    def clean(*args, **kwargs):
        return {"status": "ok", "detail": "pip-audit reported no known vulnerabilities"}

    monkeypatch.setattr(supply_chain, "run_pip_audit", clean)
    assert supply_chain.main(["--root", str(ROOT), "--live"]) == 0
    out = capsys.readouterr().out
    assert "advisories: clean — " in out
    assert "advisories: ok" not in out
