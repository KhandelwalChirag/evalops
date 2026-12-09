"""Derive the harness budget floor from the harness's own workflow.

A ceiling below the harness's own workflow is a setup defect, never a model
failure: mini-swe-agent's prompt prescribes a six-step workflow, so a 4-step
ceiling leaves the agent exploring and produces a 0-byte patch
(`ops/NORTH_STAR.md`, PASS 6 --> 7). Every floor names its source; an unknown
harness records ``floor_source="unknown"`` and is never classified.
"""

from __future__ import annotations

import math
from typing import Any, Mapping

from evalops.contracts.harness import CapabilityBudget

BudgetFloor = CapabilityBudget
UNKNOWN = "unknown"

# family -> (floor_steps, floor_timeout_s, floor_source). Nothing here is a
# guess: the step count is the workflow the harness's own prompt/config
# prescribes; the timeout is that profile's documented budget.
_FAMILY_WORKFLOW: dict[str, tuple[int, int, str]] = {
    "mini-swe-agent": (
        6,
        900,
        "mini-swe-agent prompt: six-step workflow "
        "(ops/NORTH_STAR.md); ladder profile timeout_s=900",
    ),
}


def derive_budget(manifest: Mapping[str, Any], *, multiplier: float = 2.0) -> BudgetFloor:
    """The floor the harness needs, and the limit applied on top of it."""
    manifest = manifest or {}
    metadata = manifest.get("metadata") or {}
    family = str(metadata.get("harness_family") or "")
    floor_steps, floor_timeout_s, source = 0, 0, UNKNOWN
    if family in _FAMILY_WORKFLOW:
        floor_steps, floor_timeout_s, source = _FAMILY_WORKFLOW[family]
    else:
        declared = metadata.get("workflow_steps")
        if isinstance(declared, int) and declared > 0:
            floor_steps, floor_timeout_s = declared, 0
            source = "manifest.metadata.workflow_steps"
    return BudgetFloor(
        floor_steps=floor_steps,
        floor_source=source,
        multiplier=float(multiplier),
        applied_steps=max(floor_steps, math.ceil(floor_steps * multiplier)),
        floor_timeout_s=floor_timeout_s,
        applied_timeout_s=max(floor_timeout_s, math.ceil(floor_timeout_s * multiplier)),
    )


def budget_from_manifest(
    manifest: Mapping[str, Any], *, multiplier: float = 2.0
) -> BudgetFloor:
    """The budget frozen into the manifest, or one derived from it."""
    caps = (manifest or {}).get("capabilities") or {}
    raw = caps.get("budget")
    if isinstance(raw, Mapping):
        try:
            return CapabilityBudget.from_dict(raw)
        except Exception:  # noqa: BLE001 - a malformed block is derived again
            pass
    return derive_budget(manifest, multiplier=multiplier)


def has_floor(budget: BudgetFloor) -> bool:
    """A sourced floor exists; without one nothing may be classified."""
    return budget.floor_steps > 0 and budget.floor_source != UNKNOWN


def bound_for_manifest(manifest: Mapping[str, Any]) -> tuple[int, int]:
    """The step and timeout ceilings the harness process actually gets.

    A declared ceiling wins; a manifest with none gets the applied floor
    instead of the old hard-coded 60 / 900 defaults.
    """
    caps = (manifest or {}).get("capabilities") or {}
    budget = budget_from_manifest(manifest)
    steps = caps.get("max_steps")
    timeout_s = caps.get("timeout_s")
    steps = int(steps) if steps is not None else (budget.applied_steps or 60)
    timeout_s = int(timeout_s) if timeout_s is not None else (budget.applied_timeout_s or 900)
    return steps, timeout_s


def stamp_budget(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of ``manifest`` carrying ``capabilities.budget`` (derived once)."""
    stamped = dict(manifest or {})
    caps = dict(stamped.get("capabilities") or {})
    if not isinstance(caps.get("budget"), Mapping):
        caps["budget"] = derive_budget(stamped).to_dict()
    stamped["capabilities"] = caps
    return stamped


def setup_budget_evidence(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    """Six-field evidence when the applied ceiling sits below a sourced floor."""
    floor = derive_budget(manifest)
    if not has_floor(floor):
        return None
    steps, timeout_s = bound_for_manifest(manifest)
    short_steps = steps < floor.floor_steps
    short_timeout = floor.floor_timeout_s > 0 and timeout_s < floor.floor_timeout_s
    if not (short_steps or short_timeout):
        return None
    return {
        "applied_steps": steps,
        "floor_steps": floor.floor_steps,
        "floor_source": floor.floor_source,
        "multiplier": floor.multiplier,
        "applied_timeout_s": timeout_s,
        "floor_timeout_s": floor.floor_timeout_s,
    }
