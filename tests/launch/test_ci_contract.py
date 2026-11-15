"""CI contract: every OSS-012 gate must stay wired into the workflow.

The launch gate is only credible if CI actually runs it. This test is a small
drift guard: it fails when a job, command, or Python matrix cell disappears from
``.github/workflows/ci.yml``. It does not run the jobs; it prevents the wiring
from being accidentally deleted in a refactor.
"""

from __future__ import annotations

from pathlib import Path

WORKFLOW = (
    Path(__file__).resolve().parents[2] / ".github" / "workflows" / "ci.yml"
).read_text(encoding="utf-8")


def test_ci_runs_the_full_suite_on_every_supported_python():
    assert "test:" in WORKFLOW
    assert 'python: ["3.11", "3.12", "3.13"]' in WORKFLOW
    assert "uv run pytest -q --durations=20" in WORKFLOW


def test_ci_wires_docker_browser_install_upgrade_perf_and_a11y():
    required = (
        "docker:",
        "docker version",
        "tests/test_docker_integration.py",
        "browser-e2e:",
        "playwright install --with-deps chromium",
        "tests/launch/test_browser_e2e.py",
        "install-matrix:",
        "scripts/launch/install_matrix.sh",
        "install-wsl-parity:",
        "--check --platform wsl",
        "launch-gate:",
        "tests/launch/test_upgrade_v2_state.py",
        "tests/launch/test_performance_smoke.py",
        "tests/launch/test_accessibility_smoke.py",
        "tests/launch/test_install_matrix.py",
        "release-artifacts:",
        "scripts/release/build_release.sh",
    )
    missing = [item for item in required if item not in WORKFLOW]
    assert not missing, missing


def test_ci_does_not_hide_browser_or_docker_skips():
    # The Docker job asserts the daemon before pytest; the browser job installs
    # Chromium instead of letting the module skip. Neither gate may be allowed
    # to pass only on a skip path.
    browser_job = WORKFLOW.split("browser-e2e:", 1)[1].split("\n  # ", 1)[0]
    assert "playwright install --with-deps chromium" in browser_job
    docker_job = WORKFLOW.split("  docker:", 1)[1].split("\n  # ", 1)[0]
    assert "docker version" in docker_job
