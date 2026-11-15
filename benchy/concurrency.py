"""Auto-concurrency resolution for new runs (OSS-013).

This module is the one place that turns local capacity into a concurrency
choice for a *new* run, and records where that choice came from:

- ``recommended`` — the user did not set concurrency, so the same
  ``/system/capacity`` recommendation the dashboard shows is used;
- ``explicit`` — the user set a value; it is never changed, even when it is
  above or below the recommendation;
- ``default`` — no usable recommendation exists (for example Docker is
  required but unreachable, or no slot fits); the conservative built-in
  default is used and the reason is disclosed.

The recommendation is advisory at plan/review time. Nothing here mutates a
sealed run spec, a saved plan, or ``settings.max_workers``: applying worker
concurrency stays an explicit, confirmed action in ``POST
/system/capacity:apply``.

Capacity probes are injectable, so no-Docker, low-memory, and one-CPU hosts are
deterministic tests rather than environment luck.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from benchy.planner import local_capacity
from benchy.system_health import (
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_TASK_CPUS,
    DEFAULT_TASK_MEMORY_MB,
    ConcurrencyRecommendation,
    default_docker_probe,
    recommend_for_environment,
)

SOURCE_RECOMMENDED = "recommended"
SOURCE_EXPLICIT = "explicit"
SOURCE_DEFAULT = "default"
PROVENANCE_VALUES = (SOURCE_RECOMMENDED, SOURCE_EXPLICIT, SOURCE_DEFAULT)

DEFAULT_CONCURRENCY = 2
MAX_CONCURRENCY = 64


@dataclass(frozen=True)
class CapacityFacts:
    """A small, serializable snapshot of the capacity probes."""

    cpus: float
    memory_mb: int
    max_containers: int
    docker_reachable: bool
    docker_cli_present: bool
    runtime: str
    isolated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "max_containers": self.max_containers,
            "docker_reachable": self.docker_reachable,
            "docker_available": self.docker_reachable,
            "docker_cli_present": self.docker_cli_present,
            "runtime": self.runtime,
            "isolated": self.isolated,
            "source": "benchy.planner.local_capacity",
        }


@dataclass(frozen=True)
class CapacityEvaluation:
    facts: CapacityFacts
    recommendation: ConcurrencyRecommendation
    docker_required: bool
    per_task: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            **self.facts.to_dict(),
            "docker_required": self.docker_required,
            "per_task": dict(self.per_task),
            "recommendation": self.recommendation.to_dict(),
        }


@dataclass(frozen=True)
class ConcurrencyResolution:
    """The concurrency a new run would use, with provenance and a reason."""

    concurrency: int
    source: str
    reason: str
    recommended: int
    recommendation_reason: str
    capped_by: str
    explicit: Optional[int]
    requested: Optional[int]
    default: int
    capacity: dict[str, Any]
    blocked: bool
    warnings: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        # ``source`` and ``provenance`` are the same value; the alias keeps the
        # contract obvious for both API and UI consumers.
        return {
            "concurrency": self.concurrency,
            "max_trials": self.concurrency,
            "max_per_node": self.concurrency,
            "source": self.source,
            "provenance": self.source,
            "reason": self.reason,
            "recommended": self.recommended,
            "recommendation_reason": self.recommendation_reason,
            "capped_by": self.capped_by,
            "explicit": self.explicit,
            "requested": self.requested,
            "default": self.default,
            "blocked": self.blocked,
            "warnings": list(self.warnings),
            "capacity": dict(self.capacity),
            "applied_to": "run.spec.concurrency",
            "worker_concurrency_changed": False,
        }


def read_capacity(
    *,
    capacity_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    docker_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    runtime: str = "",
    isolated: Optional[bool] = None,
) -> CapacityFacts:
    """Read capacity through injectable probes (no host or Docker in tests)."""
    capacity = dict((capacity_probe or local_capacity)())
    docker = dict((docker_probe or default_docker_probe)())
    driver = str(runtime or "").strip() or "process"
    return CapacityFacts(
        cpus=max(0.0, float(capacity.get("cpus") or 0.0)),
        memory_mb=max(0, int(capacity.get("memory_mb") or 0)),
        max_containers=max(0, int(capacity.get("max_containers") or 0)),
        docker_reachable=bool(docker.get("reachable", False)),
        docker_cli_present=bool(docker.get("cli_present", False)),
        runtime=driver,
        isolated=bool(driver == "docker") if isolated is None else bool(isolated),
    )


def evaluate_capacity(
    *,
    capacity_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    docker_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    runtime: str = "",
    per_task_cpus: float = DEFAULT_TASK_CPUS,
    per_task_memory_mb: int = DEFAULT_TASK_MEMORY_MB,
    requested: Optional[int] = None,
    safe_cap: int = DEFAULT_MAX_CONCURRENCY,
    used_cpus: float = 0.0,
    used_memory_mb: int = 0,
    used_containers: int = 0,
) -> CapacityEvaluation:
    """Evaluate local capacity, including the "Docker is required but down" case."""
    facts = read_capacity(
        capacity_probe=capacity_probe, docker_probe=docker_probe, runtime=runtime
    )
    docker_required = facts.runtime == "docker"
    available_cpus = round(max(0.0, facts.cpus - max(0.0, float(used_cpus))), 3)
    available_memory = max(0, facts.memory_mb - max(0, int(used_memory_mb)))
    available_containers = max(0, facts.max_containers - max(0, int(used_containers)))
    if docker_required and not facts.docker_reachable:
        # A Docker-only host cannot start a sandbox even when the planner's
        # static container ceiling looks healthy.
        available_containers = 0

    recommendation = recommend_for_environment(
        cpu_available=available_cpus,
        memory_available_mb=available_memory,
        container_available=available_containers,
        per_task_cpus=per_task_cpus,
        per_task_memory_mb=per_task_memory_mb,
        requested=requested,
        safe_cap=safe_cap,
        docker_required=docker_required,
        docker_reachable=facts.docker_reachable,
    )
    return CapacityEvaluation(
        facts=facts,
        recommendation=recommendation,
        docker_required=docker_required,
        per_task={
            "cpus": max(0.01, float(per_task_cpus or DEFAULT_TASK_CPUS)),
            "memory_mb": max(1, int(per_task_memory_mb or DEFAULT_TASK_MEMORY_MB)),
        },
    )


def resolve_concurrency(
    *,
    explicit: Optional[int] = None,
    capacity: CapacityEvaluation,
    default: int = DEFAULT_CONCURRENCY,
) -> ConcurrencyResolution:
    """Resolve the concurrency for a new run.

    Rules, in order:

    1. an explicit user value wins and is never changed;
    2. otherwise a positive capacity recommendation is used;
    3. otherwise the conservative default is used with a disclosed reason.
    """
    default_value = max(1, min(MAX_CONCURRENCY, int(default or DEFAULT_CONCURRENCY)))
    explicit_value = None if explicit is None else int(explicit)
    if explicit_value is not None and explicit_value < 1:
        raise ValueError("explicit concurrency must be at least 1")
    if explicit_value is not None and explicit_value > MAX_CONCURRENCY:
        raise ValueError(f"explicit concurrency must be at most {MAX_CONCURRENCY}")

    recommended = int(capacity.recommendation.concurrency)
    rec_reason = str(capacity.recommendation.reason)
    capped_by = str(capacity.recommendation.capped_by)
    warnings: list[str] = []
    capacity_payload = capacity.to_dict()

    if explicit_value is not None:
        reason = (
            f"explicit choice: {explicit_value} concurrent trial(s). The capacity "
            f"recommendation ({recommended}) was not applied because an explicit "
            "user choice always wins."
        )
        if recommended < 1:
            warnings.append(
                "capacity currently recommends no concurrent trial; the explicit "
                f"value {explicit_value} is kept and the worker will queue trials"
            )
        elif explicit_value > recommended:
            warnings.append(
                f"explicit concurrency {explicit_value} is above the local "
                f"recommendation {recommended}; the worker may queue trials"
            )
        elif explicit_value < recommended:
            warnings.append(
                f"explicit concurrency {explicit_value} is below the local "
                f"recommendation {recommended}; the run is intentionally smaller"
            )
        return ConcurrencyResolution(
            concurrency=explicit_value,
            source=SOURCE_EXPLICIT,
            reason=reason,
            recommended=recommended,
            recommendation_reason=rec_reason,
            capped_by=capped_by,
            explicit=explicit_value,
            requested=explicit_value,
            default=default_value,
            capacity=capacity_payload,
            blocked=recommended < 1,
            warnings=tuple(warnings),
        )

    if recommended >= 1:
        return ConcurrencyResolution(
            concurrency=min(recommended, MAX_CONCURRENCY),
            source=SOURCE_RECOMMENDED,
            reason=rec_reason,
            recommended=recommended,
            recommendation_reason=rec_reason,
            capped_by=capped_by,
            explicit=None,
            requested=None,
            default=default_value,
            capacity=capacity_payload,
            blocked=False,
            warnings=(),
        )

    reason = (
        f"no capacity-based recommendation is usable ({rec_reason}); using the "
        f"built-in default of {default_value} so the plan is reviewable. The run "
        "will queue until capacity is available."
    )
    warnings.append(
        "concurrency fell back to the built-in default because local capacity "
        "recommends no concurrent trial"
    )
    if capacity.docker_required and not capacity.facts.docker_reachable:
        warnings.append(
            "Docker is required but the daemon is not reachable; start would queue "
            "every trial until Docker is available"
        )
    return ConcurrencyResolution(
        concurrency=default_value,
        source=SOURCE_DEFAULT,
        reason=reason,
        recommended=recommended,
        recommendation_reason=rec_reason,
        capped_by=capped_by,
        explicit=None,
        requested=None,
        default=default_value,
        capacity=capacity_payload,
        blocked=True,
        warnings=tuple(warnings),
    )


def resolve_for_settings(
    *,
    explicit: Optional[int] = None,
    capacity_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    docker_probe: Optional[Callable[[], Mapping[str, Any]]] = None,
    runtime: str = "",
    default: int = DEFAULT_CONCURRENCY,
    per_task_cpus: float = DEFAULT_TASK_CPUS,
    per_task_memory_mb: int = DEFAULT_TASK_MEMORY_MB,
    safe_cap: int = DEFAULT_MAX_CONCURRENCY,
) -> ConcurrencyResolution:
    """Convenience wrapper: evaluate capacity, then resolve provenance."""
    evaluation = evaluate_capacity(
        capacity_probe=capacity_probe,
        docker_probe=docker_probe,
        runtime=runtime,
        per_task_cpus=per_task_cpus,
        per_task_memory_mb=per_task_memory_mb,
        safe_cap=safe_cap,
    )
    return resolve_concurrency(
        explicit=explicit, capacity=evaluation, default=default
    )
