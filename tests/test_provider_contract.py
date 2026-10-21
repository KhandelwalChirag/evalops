"""Provider conformance contract: the fake provider must pass it, and a broken
provider must fail it."""

from __future__ import annotations

from evalops.exec.fake import FakeProvider
from evalops.provider_contract import render_contract, run_contract


def test_fake_provider_satisfies_the_contract():
    results = run_contract(FakeProvider())
    failed = [r.name for r in results if not r.ok]
    assert not failed, render_contract(results)
    assert len(results) >= 7


def test_a_leaky_provider_fails_the_contract():
    """The contract has teeth: sharing sandboxes must be caught."""
    from evalops.exec.base import ExecutionProvider

    class _LeakyProvider(ExecutionProvider):
        name = "leaky"

        def __init__(self):
            self._sandbox = None

        def startup_check(self):
            return None

        def create(self, recipe, purpose):
            if self._sandbox is None:
                self._sandbox = FakeProvider().create(recipe, purpose)
            return self._sandbox

    results = run_contract(_LeakyProvider())
    failed = [r.name for r in results if not r.ok]
    assert failed, "a provider that shares sandboxes must fail the contract"
    assert "sandbox_is_fresh_per_trial" in failed
