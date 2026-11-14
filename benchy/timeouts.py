"""Trial timeout resolution.

Three budgets meet at one trial:

* the benchmark task's declared agent timeout (``task.toml [agent]
  timeout_sec``, carried on ``task.resources["timeout_s"]``),
* the harness manifest's capability timeout, and
* the run's ``budget.max_wall_clock_s``.

The old executor hard-capped every trial at the manifest's 900 s. That is
wrong for Terminal-Bench tasks that legitimately declare hours for the agent.
The effective timeout is now:

1. a per-run override (``budget.trial_timeout_s`` / ``--trial-timeout``),
2. else the task-declared agent timeout,
3. else the harness manifest timeout,
4. clamped by the run wall-clock budget and a hard ceiling.

The resolution is pure so it can be unit-tested without a sandbox, and the
executor discloses every input in ``trial.timeout`` events and the report.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

DEFAULT_TRIAL_TIMEOUT_S = 900
DEFAULT_MAX_TRIAL_TIMEOUT_S = 8 * 60 * 60


def _positive_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def task_declared_timeout_s(task: Any) -> Optional[int]:
    """The benchmark's declared agent timeout, from any supported shape."""
    # Duck-typed task objects (and the v1 ``Task`` model) may expose the value
    # directly as ``timeout_seconds``.
    for attr in ("timeout_seconds", "timeout_s", "agent_timeout_s"):
        value = _positive_int(getattr(task, attr, None))
        if value is not None:
            return value
    resources = getattr(task, "resources", None)
    if isinstance(resources, Mapping):
        for key in ("timeout_s", "agent_timeout_s"):
            value = _positive_int(resources.get(key))
            if value is not None:
                return value
    verification = getattr(task, "verification", None)
    if isinstance(verification, Mapping):
        agent = verification.get("agent")
        if isinstance(agent, Mapping):
            for key in ("timeout_s", "timeout_seconds", "timeout_sec"):
                value = _positive_int(agent.get(key))
                if value is not None:
                    return value
        for key in ("timeout_s", "timeout_seconds", "timeout_sec"):
            value = _positive_int(verification.get(key))
            if value is not None:
                return value
    metadata = getattr(task, "metadata", None)
    if isinstance(metadata, Mapping):
        for key in ("agent_timeout_s", "timeout_s", "timeout_seconds"):
            value = _positive_int(metadata.get(key))
            if value is not None:
                return value
    return None


def manifest_timeout_s(manifest: Mapping[str, Any] | None) -> Optional[int]:
    if not isinstance(manifest, Mapping):
        return None
    capabilities = manifest.get("capabilities")
    if isinstance(capabilities, Mapping):
        value = _positive_int(capabilities.get("timeout_s"))
        if value is not None:
            return value
    entrypoint = manifest.get("entrypoint")
    if isinstance(entrypoint, Mapping):
        value = _positive_int(entrypoint.get("timeout_s"))
        if value is not None:
            return value
    return None


@dataclass(frozen=True)
class TrialTimeout:
    effective_s: int
    source: str
    requested_s: int
    task_s: Optional[int]
    manifest_s: Optional[int]
    override_s: Optional[int]
    run_budget_s: int
    ceiling_s: int
    clamped_by: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "effective_s": self.effective_s,
            "source": self.source,
            "requested_s": self.requested_s,
            "task_s": self.task_s,
            "manifest_s": self.manifest_s,
            "override_s": self.override_s,
            "run_budget_s": self.run_budget_s,
            "ceiling_s": self.ceiling_s,
            "clamped_by": list(self.clamped_by),
        }


def resolve_trial_timeout(
    *,
    task: Any,
    manifest: Mapping[str, Any] | None,
    run_budget_s: Any,
    override_s: Any = None,
    ceiling_s: Any = DEFAULT_MAX_TRIAL_TIMEOUT_S,
) -> TrialTimeout:
    """Resolve and disclose the effective per-trial timeout."""
    task_value = task_declared_timeout_s(task)
    manifest_value = manifest_timeout_s(manifest)
    override_value = _positive_int(override_s)
    budget_value = _positive_int(run_budget_s) or DEFAULT_TRIAL_TIMEOUT_S
    ceiling_value = _positive_int(ceiling_s) or DEFAULT_MAX_TRIAL_TIMEOUT_S

    if override_value is not None:
        requested = override_value
        source = "run_override"
    elif task_value is not None:
        requested = task_value
        source = "task"
    elif manifest_value is not None:
        requested = manifest_value
        source = "manifest"
    else:
        requested = DEFAULT_TRIAL_TIMEOUT_S
        source = "default"

    effective = requested
    clamped_by: list[str] = []
    if effective > budget_value:
        effective = budget_value
        clamped_by.append("run_budget")
    if effective > ceiling_value:
        effective = ceiling_value
        clamped_by.append("ceiling")
    effective = max(1, effective)
    return TrialTimeout(
        effective_s=effective,
        source=source,
        requested_s=requested,
        task_s=task_value,
        manifest_s=manifest_value,
        override_s=override_value,
        run_budget_s=budget_value,
        ceiling_s=ceiling_value,
        clamped_by=tuple(clamped_by),
    )
