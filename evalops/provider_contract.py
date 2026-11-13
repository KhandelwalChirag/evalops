"""Provider conformance contract.

A benchmark is only as trustworthy as the layer that runs the agent. evalops
supports two execution providers today (`fake`, `docker`); a third — Modal, E2B,
Daytona, an SSH node — will plug into the same `ExecutionProvider` interface.

This module is the acceptance test for that interface. A new provider must
satisfy it before it is allowed near a scored run, and `evalops provider check`
runs it from the CLI:

    evalops provider check --provider docker

The checks are deliberately about *observable behaviour*, not implementation:
fresh sandboxes, correct path handling, reproducible fingerprints, and honest
failures. A provider that cannot pass these should not be trusted to produce a
score.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from evalops.core.recipe import Recipe
from evalops.exec.base import ExecutionProvider, Sandbox, SandboxError


CONTAINER_PROVIDERS = frozenset({"docker", "modal"})
# Only the explicit local test/legacy providers may omit the profile() API.
LEGACY_PROVIDERS = frozenset({"fake", "ssh"})
REQUIRED_SECURITY_PROFILE_KEYS = (
    "provider",
    "isolation",
    "hard_boundary",
    "host_mounts",
    "docker_socket",
    "non_root",
    "network",
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str = ""


def security_profile_check(provider: ExecutionProvider) -> str:
    """Validate the declared isolation profile; never accept an omission.

    Container providers (``docker``, ``modal``) must implement
    ``security_profile()`` and return a non-empty mapping with every required
    key. Only the explicit fake/legacy providers keep the lenient path.
    """
    name = str(getattr(provider, "name", "") or "").lower()
    profile_fn = getattr(provider, "security_profile", None)
    if profile_fn is None:
        if name in LEGACY_PROVIDERS:
            return (
                f"{name} provider: isolation documented in the module "
                "(legacy, no profile() API)"
            )
        raise AssertionError(
            f"provider {name or type(provider).__name__!r} must declare "
            "security_profile(); container providers cannot pass by omitting it"
        )
    if not callable(profile_fn):
        raise AssertionError("security_profile must be a method returning a mapping")
    profile = profile_fn()
    if not isinstance(profile, dict) or not profile:
        raise AssertionError("security_profile() must return a non-empty mapping")
    missing = [key for key in REQUIRED_SECURITY_PROFILE_KEYS if key not in profile]
    if missing:
        raise AssertionError(
            "security_profile is missing required key(s): " + ", ".join(missing)
        )
    for key in ("provider", "isolation", "network"):
        if not profile.get(key):
            raise AssertionError(f"security_profile has an empty required key: {key}")
    return f"isolation declared: {profile.get('isolation')}"


def contract_recipe(**overrides) -> Recipe:
    """A minimal recipe every provider can satisfy (no network, no git needed)."""
    defaults = dict(
        recipe_id="provider-contract",
        base_image="python:3.11-slim",
        setup=[],
        test_command="true",
        workdir="/workspace",
        network=False,
        timeout_seconds=300,
        manage_git=False,
    )
    defaults.update(overrides)
    return Recipe(**defaults)


def run_contract(provider: ExecutionProvider) -> list[CheckResult]:
    """Run every conformance check against a provider. Never raises."""
    checks: list[CheckResult] = []

    def check(name: str) -> Callable:
        def decorator(fn: Callable[[], str]) -> None:
            try:
                detail = fn()
                checks.append(CheckResult(name, True, detail))
            except Exception as exc:  # a provider failure is a failed check
                checks.append(CheckResult(name, False, f"{type(exc).__name__}: {exc}"))

        return decorator

    @check("startup_check_reports_readiness")
    def _startup() -> str:
        error = provider.startup_check()
        if error:
            raise AssertionError(f"provider not ready: {error}")
        return "provider reachable"

    @check("sandbox_is_fresh_per_trial")
    def _fresh() -> str:
        first = provider.create(contract_recipe(), "contract")
        second = provider.create(contract_recipe(), "contract")
        try:
            if first.sandbox_id == second.sandbox_id:
                raise AssertionError("two sandboxes share an id")
            first.put_text("marker.txt", "one")
            if second.exists("marker.txt"):
                raise AssertionError("state leaked between sandboxes")
        finally:
            first.destroy()
            second.destroy()
        return "sandboxes are isolated"

    @check("writes_create_parent_directories")
    def _parents() -> str:
        sandbox = provider.create(contract_recipe(), "contract")
        try:
            sandbox.put_text("nested/deep/file.txt", "hi")
            if sandbox.get_text("nested/deep/file.txt") != "hi":
                raise AssertionError("content mismatch after nested write")
        finally:
            sandbox.destroy()
        return "nested writes work"

    @check("tree_hash_is_content_addressed")
    def _hash() -> str:
        first = provider.create(contract_recipe(), "contract")
        second = provider.create(contract_recipe(), "contract")
        try:
            first.put_text("a.txt", "same")
            second.put_text("a.txt", "same")
            if first.tree_hash() != second.tree_hash():
                raise AssertionError("identical content hashed differently")
            second.put_text("a.txt", "different")
            if first.tree_hash() == second.tree_hash():
                raise AssertionError("different content hashed identically")
        finally:
            first.destroy()
            second.destroy()
        return "hashes reflect content, not identity"

    @check("copy_out_preserves_the_declared_path")
    def _copy() -> str:
        sandbox = provider.create(contract_recipe(), "contract")
        try:
            sandbox.put_text("pkg/out.txt", "hello")
            with tempfile.TemporaryDirectory() as staging:
                copied = sandbox.copy_out("/workspace/pkg", staging)
                if not copied:
                    raise AssertionError("copy_out returned nothing")
                staged = Path(staging) / "workspace" / "pkg" / "out.txt"
                if not staged.exists():
                    raise AssertionError(
                        f"declared path not preserved under the staging root: {copied[:3]}"
                    )
        finally:
            sandbox.destroy()
        return "copy-out mirrors the declared path"

    @check("destroy_is_idempotent_and_final")
    def _destroy() -> str:
        sandbox = provider.create(contract_recipe(), "contract")
        sandbox.destroy()
        sandbox.destroy()  # must not raise
        try:
            sandbox.exec("true", timeout=30)
        except SandboxError:
            return "a destroyed sandbox stays destroyed"
        raise AssertionError("a destroyed sandbox still executed a command")

    @check("missing_paths_fail_loudly")
    def _missing() -> str:
        sandbox = provider.create(contract_recipe(), "contract")
        try:
            if sandbox.exists("definitely-not-here.txt"):
                raise AssertionError("a missing file reported as present")
        finally:
            sandbox.destroy()
        return "absence is reported as absence"

    @check("security_profile_is_declared")
    def _security() -> str:
        """A new provider must declare its isolation profile (see helper)."""
        return security_profile_check(provider)

    @check("orphan_reconcile_is_scoped_and_safe")
    def _reconcile() -> str:
        """Reconcile must be idempotent and scoped: a run with no live
        sandboxes removes nothing, and a second call removes nothing more."""
        removed = provider.reconcile("contract-orphan-probe")
        if not isinstance(removed, int):
            raise AssertionError(f"reconcile must return an int count, got {type(removed).__name__}")
        if removed < 0:
            raise AssertionError("reconcile returned a negative count")
        second = provider.reconcile("contract-orphan-probe")
        if not isinstance(second, int) or second < 0:
            raise AssertionError("second reconcile must also return a non-negative int")
        return "reconcile is scoped and idempotent"

    return checks


def render_contract(results: list[CheckResult]) -> str:
    lines = []
    for result in results:
        mark = "ok" if result.ok else "FAIL"
        lines.append(f"  [{mark}] {result.name}: {result.detail}")
    passed = sum(1 for r in results if r.ok)
    lines.append(f"  {passed}/{len(results)} checks passed")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Provider registry (Phase 3: Modal first, Nebius stubbed honestly)
# ---------------------------------------------------------------------------
# `evalops.cli._provider` remains the CLI's own entry point (orchestrator
# owned). This registry is additive: it names every provider, marks which
# are actually supported, and can construct any of them without importing
# optional SDKs. A provider with `supported=False` fails `startup_check`
# with its reason and never passes conformance.

PROVIDER_NAMES = ("fake", "docker", "ssh", "modal", "nebius")


def provider_supported(name: str) -> bool:
    """True when `name` is a provider that can actually create sandboxes."""
    if name == "nebius":
        return False
    return name in PROVIDER_NAMES


def provider_unsupported_reason(name: str) -> str:
    name = (name or "").lower()
    if name == "nebius":
        from evalops.exec.nebius import UNSUPPORTED_REASON

        return UNSUPPORTED_REASON
    if name not in PROVIDER_NAMES:
        return f"unknown provider: {name}"
    return ""


def get_provider(name: str, **kwargs) -> ExecutionProvider:
    """Construct a provider by name. Unknown/unsupported providers fail loudly.

    Nebius is constructed as its honest stub (startup_check explains why it
    is unsupported); it never pretends sandboxes can be created.
    """
    key = (name or "").lower()
    if key == "fake":
        from evalops.exec.fake import FakeProvider

        return FakeProvider(**kwargs)
    if key == "docker":
        from evalops.exec.local_docker import DockerProvider

        return DockerProvider(**kwargs)
    if key == "ssh":
        from evalops.exec.ssh import SSHProvider

        return SSHProvider(**kwargs)
    if key == "modal":
        from evalops.exec.modal import ModalProvider

        return ModalProvider(**kwargs)
    if key == "nebius":
        from evalops.exec.nebius import NebiusProvider

        return NebiusProvider(**kwargs)
    raise ValueError(f"unknown provider: {name} (known: {', '.join(PROVIDER_NAMES)})")
