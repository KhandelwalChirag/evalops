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


def _trigger_block() -> str:
    """The ``on:`` block: everything before the first top-level job map."""
    return WORKFLOW.split("\njobs:", 1)[0]


def test_pr_branch_push_runs_the_suite_once_per_sha():
    # A PR head SHA must get exactly one suite. With an unfiltered `push`
    # trigger every branch push also started a second, identical suite, which
    # doubled cost and left mergeStateStatus BLOCKED while the sibling suite was
    # still queued (t_700b1ea8). `pull_request` covers branches; `push` is
    # limited to master so merging is still validated.
    triggers = _trigger_block()
    push_filters: list[str] = []
    in_push = False
    for line in triggers.splitlines():
        if line.strip() == "push:":
            in_push = True
            continue
        if in_push:
            if line.startswith("    "):
                push_filters.append(line.strip())
            elif line.strip():
                break
    assert push_filters == ["branches: [master]"], push_filters
    assert "pull_request:" in triggers
    # No path filter: skips would silently mark required checks as expected.
    assert "paths:" not in triggers


def test_nightly_and_manual_triggers_keep_their_jobs():
    triggers = _trigger_block()
    assert "schedule:" in triggers
    assert 'cron: "0 3 * * *"' in triggers
    assert "workflow_dispatch:" in triggers
    for job in ("provider:", "agent-eval:", "harness-matrix:"):
        assert job in WORKFLOW, job
    nightly_gate = (
        "if: github.event_name == 'schedule' || "
        "github.event_name == 'workflow_dispatch'"
    )
    assert WORKFLOW.count(nightly_gate) == 3


def test_ci_does_not_hide_browser_or_docker_skips():
    # The Docker job asserts the daemon before pytest; the browser job installs
    # Chromium instead of letting the module skip. Neither gate may be allowed
    # to pass only on a skip path.
    browser_job = WORKFLOW.split("browser-e2e:", 1)[1].split("\n  # ", 1)[0]
    assert "playwright install --with-deps chromium" in browser_job
    docker_job = WORKFLOW.split("  docker:", 1)[1].split("\n  # ", 1)[0]
    assert "docker version" in docker_job
