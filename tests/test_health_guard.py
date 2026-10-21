"""Health gate for `tb-run`: a BROKEN health report blocks a scored run."""

from __future__ import annotations

from evalops.cli import health_gate


def test_missing_health_report_does_not_block():
    assert health_gate(None, force=False) is None


def test_healthy_report_does_not_block():
    assert health_gate({"ok": True}, force=False) is None


def test_broken_report_blocks_without_force():
    message = health_gate({"ok": False}, force=False)
    assert message and "BROKEN" in message
    assert "--force" in message


def test_broken_report_runs_with_explicit_force():
    assert health_gate({"ok": False}, force=True) is None
