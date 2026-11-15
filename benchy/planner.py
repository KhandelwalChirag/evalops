"""Run planner: resolve the exact measurement before a container exists."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from benchy.config import Settings
from benchy.costing import CostStatus, combine_statuses
from benchy.domain import (
    BenchmarkVersion,
    RunPlan,
    RunSpec,
    TaskDef,
)
from benchy.errors import CapacityImpossible, ValidationError
from benchy.hashing import sha256_json
from benchy.store import Store


def format_usd(value: float | None) -> str:
    """Format a USD amount without collapsing sub-cent budgets to ``$0.00``.

    ``$0.00`` is reserved for an actual zero. Sub-cent values keep enough
    decimals to show the exact cap (up to 8 decimals, trailing zeros trimmed).
    """
    if value is None:
        return "unknown"
    numeric = float(value)
    if numeric == 0:
        return "$0.00"
    if abs(numeric) >= 0.01:
        return f"${numeric:.2f}"
    text = f"{numeric:.8f}".rstrip("0").rstrip(".")
    if text in {"", "-0", "0"}:
        text = "0.00"
    return f"${text}"


def _env_positive(name: str) -> float | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def local_capacity() -> dict[str, Any]:
    """Return the sandbox capacity this node will admit.

    Detection is Linux-shaped (``os.cpu_count`` and ``/proc/meminfo``) and
    applies an 85% headroom. An operator may declare the enforced capacity
    explicitly with ``BENCHY_NODE_CPUS`` / ``BENCHY_NODE_MEMORY_MB``; those
    values are used as-is because the operator is asserting what the node can
    actually enforce (for example a cgroup limit larger than MemTotal in a
    container). Overrides never raise a task above what the runtime enforces;
    they only stop the planner from refusing a limit the node already accepts.
    """
    cpu_override = _env_positive("BENCHY_NODE_CPUS")
    memory_override = _env_positive("BENCHY_NODE_MEMORY_MB")
    cpus = cpu_override or float(os.cpu_count() or 2)
    memory_mb = 4096
    try:
        info = Path("/proc/meminfo").read_text()
        for line in info.splitlines():
            if line.startswith("MemTotal:"):
                memory_mb = int(line.split()[1]) // 1024
                break
    except OSError:
        pass
    if memory_override:
        capacity_memory = int(memory_override)
    else:
        # Leave a little headroom for the API/worker; never oversubscribe.
        capacity_memory = max(1024, int(memory_mb * 0.85))
    return {
        "cpus": max(1.0, cpus if cpu_override else cpus - 1.0),
        "memory_mb": capacity_memory,
        "max_containers": max(1, min(16, int(cpus))),
    }


@dataclass
class PlannedRun:
    plan: RunPlan
    excluded: list[dict[str, str]]


class Planner:
    def __init__(self, settings: Settings, store: Store):
        self.settings = settings
        self.store = store

    def plan(
        self,
        spec: RunSpec,
        *,
        benchmark_versions: dict[str, BenchmarkVersion],
        manifest_hash: str,
        runtime: str = "process",
        health_by_bmv: dict[str, dict[str, str]] | None = None,
    ) -> PlannedRun:
        if not spec.arms:
            raise ValidationError("run has no arms")
        bmv_ids = {arm.benchmark_version_id for arm in spec.arms}
        for bmv_id in bmv_ids:
            if bmv_id not in benchmark_versions:
                raise ValidationError(f"benchmark version is not registered: {bmv_id}")
        arms_by_bmv: dict[str, list] = {}
        for arm in spec.arms:
            arms_by_bmv.setdefault(arm.benchmark_version_id, []).append(arm)

        # Resolve the task subset per arm. A task id may exist in more than one
        # benchmark version; the frozen version disambiguates it.
        selected: dict[str, list[TaskDef]] = {}
        found_ids: set[str] = set()
        for bmv_id in bmv_ids:
            bmv = benchmark_versions[bmv_id]
            by_id = {task.task_id: task for task in bmv.tasks}
            selected[bmv_id] = [by_id[tid] for tid in spec.task_ids if tid in by_id]
            found_ids.update(task.task_id for task in selected[bmv_id])
        missing = [task_id for task_id in spec.task_ids if task_id not in found_ids]
        if missing:
            raise ValidationError(
                f"tasks are not part of the selected benchmark versions: {', '.join(missing)}",
                fields={"task_ids": f"unknown: {', '.join(missing)}"},
            )

        warnings: list[str] = []
        excluded: list[dict[str, str]] = []
        resolved: list[dict[str, Any]] = []
        runnable: list[tuple[str, TaskDef]] = []
        for bmv_id in sorted(bmv_ids):
            bmv = benchmark_versions[bmv_id]
            for task in selected[bmv_id]:
                task_id = task.task_id
                health = (health_by_bmv or {}).get(bmv_id, {}).get(task_id, bmv.health)
                recipe_id = sha256_json(
                    {
                        "task": task.fingerprint,
                        "manifest": manifest_hash,
                        "runtime": runtime,
                    }
                )[:16]
                if health == "broken":
                    excluded.append(
                        {
                            "task_id": task_id,
                            "benchmark_version_id": bmv_id,
                            "reason": "health gate failed for this task; excluded before scoring",
                        }
                    )
                    resolved.append(
                        {
                            "task_id": task_id,
                            "benchmark_version_id": bmv_id,
                            "health": "broken",
                            "recipe_id": "",
                        }
                    )
                    continue
                if health == "unknown":
                    warnings.append(
                        f"task {task_id} ({bmv_id}): health is unknown; it will run but may be "
                        f"excluded if health fails"
                    )
                runnable.append((bmv_id, task))
                resolved.append(
                    {
                        "task_id": task_id,
                        "benchmark_version_id": bmv_id,
                        "health": health,
                        "recipe_id": recipe_id,
                    }
                )

        # --- capacity -----------------------------------------------------
        capacity = local_capacity()
        max_cpus = 0.0
        max_mem = 0
        per_trial_seconds = 0
        for _, task in runnable:
            max_cpus = max(max_cpus, float(task.resources.get("cpus") or 1.0))
            max_mem = max(max_mem, int(task.resources.get("memory_mb") or 512))
            simulate = task.metadata.get("simulate") or {}
            calls = int(simulate.get("calls") or 2)
            per_trial_seconds = max(
                per_trial_seconds,
                int(simulate.get("seconds") or max(8, 4 + calls * 3)),
            )
        if max_cpus > capacity["cpus"] or max_mem > capacity["memory_mb"]:
            kept: list[tuple[str, TaskDef]] = []
            for bmv_id, task in runnable:
                task_cpus = float(task.resources.get("cpus") or 1.0)
                task_mem = int(task.resources.get("memory_mb") or 512)
                if task_cpus > capacity["cpus"] or task_mem > capacity["memory_mb"]:
                    reason = (
                        f"task floor requires {task_cpus:g} CPU / {task_mem} MB; node has "
                        f"{capacity['cpus']:g} CPU / {capacity['memory_mb']} MB"
                    )
                    excluded.append(
                        {
                            "task_id": task.task_id,
                            "benchmark_version_id": bmv_id,
                            "reason": reason,
                        }
                    )
                    for row in resolved:
                        if (
                            row["task_id"] == task.task_id
                            and row["benchmark_version_id"] == bmv_id
                            and row.get("health") != "broken"
                        ):
                            row["health"] = "excluded"
                    warnings.append(f"{task.task_id}: {reason}")
                else:
                    kept.append((bmv_id, task))
            runnable = kept
        if not runnable:
            reasons = "; ".join(
                f"{item['task_id']}: {item['reason']}" for item in excluded[-5:]
            )
            raise CapacityImpossible(
                "no task fits this node; every task was excluded with its requirement"
                + (f": {reasons}" if reasons else "")
            )
        max_cpus = max(float(task.resources.get("cpus") or 1.0) for _, task in runnable)
        max_mem = max(int(task.resources.get("memory_mb") or 512) for _, task in runnable)
        containers = min(spec.concurrency.max_trials, capacity["max_containers"])

        # --- matrix / estimates ------------------------------------------
        trials = sum(
            len(arms_by_bmv[bmv_id]) * spec.trials_per_task
            for bmv_id, _ in runnable
        )
        if not trials:
            raise ValidationError("no runnable trials after exclusions")
        arm_statuses = [arm.model.cost_status for arm in spec.arms]
        cost_status = combine_statuses(arm_statuses)
        estimated_cost: float | None = 0.0
        unknown_price = cost_status == CostStatus.UNKNOWN.value
        for bmv_id, task in runnable:
            simulate = task.metadata.get("simulate") or {}
            calls = int(simulate.get("calls") or 2)
            prompt_tokens = int(simulate.get("prompt_tokens") or 1800 * calls)
            completion_tokens = int(simulate.get("completion_tokens") or 600 * calls)
            for arm in arms_by_bmv[bmv_id]:
                model = arm.model
                if not model.price_known:
                    unknown_price = True
                    estimated_cost = None
                    break
                if estimated_cost is not None:
                    estimated_cost += spec.trials_per_task * (
                        prompt_tokens / 1_000_000 * model.input_per_1m
                        + completion_tokens / 1_000_000 * model.output_per_1m
                    )
            if estimated_cost is None:
                break
        if estimated_cost is not None:
            estimated_cost = round(estimated_cost, 4)
        if unknown_price:
            cost_status = CostStatus.UNKNOWN.value
            estimated_cost = None
            warnings.append(
                "at least one model has an unknown price; cost is reported as unknown, "
                "never $0.00, and token caps enforce the budget"
            )
        elif cost_status == CostStatus.KNOWN_FREE.value:
            warnings.append(
                "every model price is explicitly zero (free tier); the plan estimate "
                "is $0.00 and the report will say known free, not unknown"
            )
        if spec.budget.max_prompt_tokens and any(
            not arm.model.price_known for arm in spec.arms
        ):
            warnings.append(
                "unknown-price model: prompt/completion token caps are the hard budget"
            )

        wall_clock = 0
        if per_trial_seconds and trials:
            waves = max(1, (trials + max(1, containers) - 1) // max(1, containers))
            wall_clock = per_trial_seconds * waves

        budget_ok = True
        if spec.budget.max_usd is not None and estimated_cost is not None:
            if estimated_cost > spec.budget.max_usd:
                budget_ok = False
                warnings.append(
                    f"estimated cost {format_usd(estimated_cost)} exceeds the "
                    f"{format_usd(spec.budget.max_usd)} cap"
                )
        if spec.budget.max_wall_clock_s and wall_clock > spec.budget.max_wall_clock_s:
            budget_ok = False
            warnings.append(
                f"estimated wall clock {wall_clock}s exceeds the "
                f"{spec.budget.max_wall_clock_s}s cap"
            )
        if spec.verification.repeats < 2:
            warnings.append(
                "verifier repeats < 2: verdict confidence is lower; the report discloses "
                "the exact number of repeats"
            )

        plan = RunPlan(
            run_id=spec.run_id,
            resolved_tasks=resolved,
            arms=len(spec.arms),
            trials=trials,
            estimated_cost_usd=estimated_cost,
            estimated_wall_clock_s=wall_clock,
            node_requirements={
                "cpus": max_cpus,
                "memory_mb": max_mem,
                "containers": containers,
                "runtime": runtime,
                "isolated": runtime == "docker",
                "capacity": capacity,
            },
            budget_ok=budget_ok,
            cost_status=cost_status,
            warnings=warnings,
        )
        return PlannedRun(plan=plan, excluded=excluded)
