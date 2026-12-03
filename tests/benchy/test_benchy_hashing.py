"""Unit tests for the shared clock helpers in ``benchy.hashing``."""

from __future__ import annotations


def test_now_at_least_never_returns_below_previous():
    from benchy.hashing import now, now_at_least

    future = now() + 3600.0
    assert now_at_least(future) == future

    current = now_at_least(0.0)
    assert isinstance(current, float)
    assert abs(current - now()) < 5.0
