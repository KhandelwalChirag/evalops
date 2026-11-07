"""Modal + Nebius provider tests: conformance, registry, honest skips.

Without credentials nothing here fakes green:
- Modal live conformance SKIPS (never passes) without MODAL_TOKEN_*.
- Nebius is an honest stub: startup explains, create raises loudly.
- The injected-fake path proves the Modal adapter honouring the contract
  offline; the leaky-provider test proves the suite has teeth.
"""

from __future__ import annotations

import os

import pytest

from evalops.exec.base import SandboxError
from evalops.exec.fake import FakeProvider
from evalops.provider_contract import (
    PROVIDER_NAMES,
    get_provider,
    provider_supported,
    provider_unsupported_reason,
    render_contract,
    run_contract,
)


_SHARED_FAKE = FakeProvider()


def _fake_transport(recipe, purpose, *, run_id="", trial_id=""):
    return _SHARED_FAKE.create(recipe, purpose, run_id=run_id, trial_id=trial_id)


def test_registry_names_modal_and_nebius():
    assert "modal" in PROVIDER_NAMES
    assert "nebius" in PROVIDER_NAMES
    assert provider_supported("modal") is True
    assert provider_supported("nebius") is False
    assert provider_supported("unknown-provider") is False
    assert provider_unsupported_reason("nebius")
    assert provider_unsupported_reason("unknown-provider")


def test_get_provider_constructs_modal_and_nebius():
    modal = get_provider("modal")
    assert modal.name == "modal"
    nebius = get_provider("nebius")
    assert nebius.name == "nebius"
    with pytest.raises(ValueError):
        get_provider("not-a-provider")


def test_modal_without_credentials_fails_loudly(monkeypatch):
    monkeypatch.delenv("MODAL_TOKEN_ID", raising=False)
    monkeypatch.delenv("MODAL_TOKEN_SECRET", raising=False)
    provider = get_provider("modal")
    reason = provider.startup_check()
    # Either the SDK is missing or the credentials are missing; both are
    # honest "not ready" reasons, never a pass.
    assert reason is not None
    assert "modal" in reason.lower()
    with pytest.raises(SandboxError):
        from evalops.provider_contract import contract_recipe

        provider.create(contract_recipe(), "contract")


def test_modal_with_fake_transport_passes_contract():
    from evalops.exec.modal import ModalProvider

    provider = ModalProvider(transport_factory=_fake_transport)
    assert provider.startup_check() is None
    results = run_contract(provider)
    failed = [r.name for r in results if not r.ok]
    assert not failed, render_contract(results)
    assert len(results) >= 9  # 7 original + security + reconcile


def test_modal_security_profile_is_declared():
    from evalops.exec.modal import ModalProvider

    profile = ModalProvider(transport_factory=_fake_transport).security_profile()
    assert profile["provider"] == "modal"
    assert profile["isolation"]
    assert "loopback" in profile["gateway_note"]


def test_modal_orphan_reconcile_is_scoped():
    provider = get_provider("modal")
    # Best-effort: without creds it removes nothing and never raises.
    assert provider.reconcile("no-such-run") == 0


@pytest.mark.skipif(
    not os.environ.get("MODAL_TOKEN_ID") or not os.environ.get("MODAL_TOKEN_SECRET"),
    reason="MODAL_TOKEN_ID/MODAL_TOKEN_SECRET not set; live Modal conformance skipped, not faked",
)
def test_modal_live_conformance():
    """Live Modal run — skipped cleanly without credentials (never fake green)."""
    provider = get_provider("modal")
    assert provider.startup_check() is None
    results = run_contract(provider)
    failed = [r.name for r in results if not r.ok]
    assert not failed, render_contract(results)


def test_nebius_is_honest_stub():
    provider = get_provider("nebius")
    reason = provider.startup_check()
    assert reason is not None
    assert "nebius" in reason.lower()
    assert "not implemented" in reason.lower()
    from evalops.provider_contract import contract_recipe

    with pytest.raises(SandboxError) as excinfo:
        provider.create(contract_recipe(), "contract")
    assert "nebius" in str(excinfo.value).lower()
    assert provider.reconcile("any-run") == 0
    # A stub can never be conformant.
    results = run_contract(provider)
    assert not all(r.ok for r in results)
    assert any(r.name == "startup_check_reports_readiness" and not r.ok for r in results)


def test_leaky_provider_fails_the_contract():
    """The suite has teeth: a provider sharing sandboxes must fail."""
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
    assert "sandbox_is_fresh_per_trial" in failed
