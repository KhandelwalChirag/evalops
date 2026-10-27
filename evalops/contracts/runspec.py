"""RunSpec: the immutable measurement request.

The API accepts a RunSpec; the planner turns it into a RunPlan before any
container is created. A RunSpec is never edited. A changed measurement is a new
run.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional

from evalops.contracts.base import (
    ContractError,
    check_schema,
    normalize_digest,
    opt_dict,
    opt_int,
    opt_list,
    opt_str,
    reject_unknown,
    req_bool,
    req_dict,
    req_int,
    req_list,
    req_number,
    req_str,
    require_prefix,
)
from evalops.core.hashing import hash_json


VERIFIER_MODES = frozenset({"patch", "artifact"})
SECRET_PREFIX = "secret://"


@dataclass(frozen=True)
class BenchmarkSpec:
    name: str
    version: str
    digest: str
    source: str
    task_ids: list[str]
    verifier_mode: str = "artifact"

    def __post_init__(self) -> None:
        if not self.name or not self.version or not self.source:
            raise ContractError("benchmark: name, version, and source must not be empty")
        if not self.task_ids:
            raise ContractError("benchmark.task_ids: must not be empty")
        if self.verifier_mode not in VERIFIER_MODES:
            raise ContractError(
                f"benchmark.verifier_mode: expected one of {sorted(VERIFIER_MODES)}"
            )
        normalized = normalize_digest(self.digest)
        if normalized != self.digest:
            object.__setattr__(self, "digest", normalized)
        # Canonical order is part of the measurement identity: a set and its
        # permutation must produce the same run hash.
        object.__setattr__(self, "task_ids", sorted(set(self.task_ids)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "digest": self.digest,
            "source": self.source,
            "task_ids": list(self.task_ids),
            "verifier_mode": self.verifier_mode,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "benchmark") -> "BenchmarkSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data, {"name", "version", "digest", "source", "task_ids", "verifier_mode"}, where
        )
        return cls(
            name=req_str(data, "name", where),
            version=req_str(data, "version", where),
            digest=req_str(data, "digest", where),
            source=req_str(data, "source", where),
            task_ids=sorted({str(t) for t in req_list(data, "task_ids", where)}),
            verifier_mode=opt_str(data, "verifier_mode", "artifact", where),
        )


@dataclass(frozen=True)
class ModelSpec:
    id: str
    label: str
    base_url_secret_ref: str
    api_key_secret_ref: str
    params: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.id or not self.label:
            raise ContractError("model: id and label must not be empty")
        for ref_name, ref in (
            ("base_url_secret_ref", self.base_url_secret_ref),
            ("api_key_secret_ref", self.api_key_secret_ref),
        ):
            if not ref.startswith(SECRET_PREFIX):
                raise ContractError(f"model.{ref_name}: must start with {SECRET_PREFIX!r}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "base_url_secret_ref": self.base_url_secret_ref,
            "api_key_secret_ref": self.api_key_secret_ref,
            "params": dict(self.params),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "model") -> "ModelSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data,
            {"id", "label", "base_url_secret_ref", "api_key_secret_ref", "params"},
            where,
        )
        return cls(
            id=req_str(data, "id", where),
            label=req_str(data, "label", where),
            base_url_secret_ref=req_str(data, "base_url_secret_ref", where),
            api_key_secret_ref=req_str(data, "api_key_secret_ref", where),
            params=opt_dict(data, "params", where),
        )


@dataclass(frozen=True)
class Budget:
    max_usd: float
    max_agent_steps: int = 60
    max_wall_clock_s: int = 3600

    def __post_init__(self) -> None:
        object.__setattr__(self, "max_usd", float(self.max_usd))
        if self.max_usd <= 0:
            raise ContractError("budget.max_usd: must be positive")
        if self.max_agent_steps < 0:
            raise ContractError("budget.max_agent_steps: must be non-negative")
        if self.max_wall_clock_s <= 0:
            raise ContractError("budget.max_wall_clock_s: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_usd": self.max_usd,
            "max_agent_steps": self.max_agent_steps,
            "max_wall_clock_s": self.max_wall_clock_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "budget") -> "Budget":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"max_usd", "max_agent_steps", "max_wall_clock_s"}, where)
        return cls(
            max_usd=req_number(data, "max_usd", where),
            max_agent_steps=opt_int(data, "max_agent_steps", 60, where),
            max_wall_clock_s=opt_int(data, "max_wall_clock_s", 3600, where),
        )


@dataclass(frozen=True)
class Concurrency:
    max_trials: int = 1
    max_per_node: int = 1
    node_selector: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.max_trials < 1:
            raise ContractError("concurrency.max_trials: must be at least 1")
        if self.max_per_node < 1:
            raise ContractError("concurrency.max_per_node: must be at least 1")

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_trials": self.max_trials,
            "max_per_node": self.max_per_node,
            "node_selector": dict(self.node_selector),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "concurrency") -> "Concurrency":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"max_trials", "max_per_node", "node_selector"}, where)
        selector = opt_dict(data, "node_selector", where)
        return cls(
            max_trials=opt_int(data, "max_trials", 1, where),
            max_per_node=opt_int(data, "max_per_node", 1, where),
            node_selector={str(k): str(v) for k, v in selector.items()},
        )


@dataclass(frozen=True)
class Retries:
    max_infra: int = 2
    max_verifier: int = 1

    def __post_init__(self) -> None:
        if self.max_infra < 0 or self.max_verifier < 0:
            raise ContractError("retries: values must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {"max_infra": self.max_infra, "max_verifier": self.max_verifier}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "retries") -> "Retries":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"max_infra", "max_verifier"}, where)
        return cls(
            max_infra=opt_int(data, "max_infra", 2, where),
            max_verifier=opt_int(data, "max_verifier", 1, where),
        )


@dataclass(frozen=True)
class RunSpec:
    project_id: str
    harness_manifest_id: str
    benchmark: BenchmarkSpec
    models: list[ModelSpec]
    trials_per_task: int = 1
    budget: Budget = field(default_factory=lambda: Budget(max_usd=5.0))
    concurrency: Concurrency = field(default_factory=Concurrency)
    retries: Retries = field(default_factory=Retries)
    recipe_id: str = ""
    run_id: str = ""
    baseline_run_id: Optional[str] = None
    schedule: Optional[dict[str, Any]] = None
    retention_days: int = 30
    idempotency_key: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)
    spec_hash: str = ""
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"run spec: unsupported schema_version {self.schema_version}")
        require_prefix(self.project_id, "proj", "run_spec.project_id")
        require_prefix(self.harness_manifest_id, "harn", "run_spec.harness_manifest_id")
        if self.recipe_id:
            require_prefix(self.recipe_id, "rec", "run_spec.recipe_id")
        if not self.models:
            raise ContractError("run_spec.models: at least one model is required")
        if self.trials_per_task < 1:
            raise ContractError("run_spec.trials_per_task: must be at least 1")
        if self.retention_days < 1:
            raise ContractError("run_spec.retention_days: must be at least 1")
        if self.baseline_run_id is not None:
            require_prefix(self.baseline_run_id, "run", "run_spec.baseline_run_id")
        if self.run_id:
            require_prefix(self.run_id, "run", "run_spec.run_id")
        if self.spec_hash:
            expected = self.digest()
            if self.spec_hash != expected:
                raise ContractError("run_spec.spec_hash: does not match the measurement")

    def measurement_payload(self) -> dict[str, Any]:
        """Everything that changes what is measured. Identity/display fields excluded."""
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "harness_manifest_id": self.harness_manifest_id,
            "recipe_id": self.recipe_id,
            "benchmark": self.benchmark.to_dict(),
            "models": [m.to_dict() for m in self.models],
            "trials_per_task": self.trials_per_task,
            "budget": self.budget.to_dict(),
            "concurrency": self.concurrency.to_dict(),
            "retries": self.retries.to_dict(),
            "baseline_run_id": self.baseline_run_id,
        }

    def digest(self) -> str:
        return hash_json(self.measurement_payload())

    def seal(self, run_id: str, *, spec_hash: Optional[str] = None) -> "RunSpec":
        require_prefix(run_id, "run", "run_spec.run_id")
        expected = spec_hash or self.digest()
        if expected != self.digest():
            raise ContractError("run_spec.spec_hash: does not match the measurement")
        return replace(self, run_id=run_id, spec_hash=expected)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "project_id": self.project_id,
            "harness_manifest_id": self.harness_manifest_id,
            "recipe_id": self.recipe_id,
            "benchmark": self.benchmark.to_dict(),
            "models": [m.to_dict() for m in self.models],
            "trials_per_task": self.trials_per_task,
            "budget": self.budget.to_dict(),
            "concurrency": self.concurrency.to_dict(),
            "retries": self.retries.to_dict(),
            "baseline_run_id": self.baseline_run_id,
            "schedule": self.schedule,
            "retention_days": self.retention_days,
            "idempotency_key": self.idempotency_key,
            "metadata": dict(self.metadata),
            "spec_hash": self.spec_hash,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "run_spec") -> "RunSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "run_id",
                "project_id",
                "harness_manifest_id",
                "recipe_id",
                "benchmark",
                "models",
                "trials_per_task",
                "budget",
                "concurrency",
                "retries",
                "baseline_run_id",
                "schedule",
                "retention_days",
                "idempotency_key",
                "metadata",
                "spec_hash",
            },
            where,
        )
        models = [
            ModelSpec.from_dict(item, f"{where}.models[{i}]")
            for i, item in enumerate(req_list(data, "models", where))
        ]
        if not models:
            raise ContractError("run_spec.models: at least one model is required")
        return cls(
            project_id=req_str(data, "project_id", where),
            harness_manifest_id=req_str(data, "harness_manifest_id", where),
            recipe_id=opt_str(data, "recipe_id", "", where),
            benchmark=BenchmarkSpec.from_dict(
                req_dict(data, "benchmark", where), f"{where}.benchmark"
            ),
            models=models,
            trials_per_task=opt_int(data, "trials_per_task", 1, where),
            budget=Budget.from_dict(opt_dict(data, "budget", where), f"{where}.budget"),
            concurrency=Concurrency.from_dict(
                opt_dict(data, "concurrency", where), f"{where}.concurrency"
            ),
            retries=Retries.from_dict(opt_dict(data, "retries", where), f"{where}.retries"),
            run_id=opt_str(data, "run_id", "", where),
            baseline_run_id=(data.get("baseline_run_id") or None),
            schedule=(data.get("schedule") or None),
            retention_days=opt_int(data, "retention_days", 30, where),
            idempotency_key=opt_str(data, "idempotency_key", "", where),
            metadata=opt_dict(data, "metadata", where),
            spec_hash=opt_str(data, "spec_hash", "", where),
        )


@dataclass(frozen=True)
class ResolvedTask:
    task_id: str
    recipe_id: str
    health: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {"task_id": self.task_id, "recipe_id": self.recipe_id, "health": self.health}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "resolved_task") -> "ResolvedTask":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"task_id", "recipe_id", "health"}, where)
        return cls(
            task_id=req_str(data, "task_id", where),
            recipe_id=req_str(data, "recipe_id", where),
            health=opt_str(data, "health", "ok", where),
        )


@dataclass(frozen=True)
class NodeRequirements:
    cpus: float
    memory_mb: int
    max_containers: int = 1

    def __post_init__(self) -> None:
        if self.cpus <= 0 or self.memory_mb <= 0 or self.max_containers < 1:
            raise ContractError("node_requirements: values must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "max_containers": self.max_containers,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "node_requirements") -> "NodeRequirements":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"cpus", "memory_mb", "max_containers"}, where)
        return cls(
            cpus=req_number(data, "cpus", where),
            memory_mb=req_int(data, "memory_mb", where),
            max_containers=opt_int(data, "max_containers", 1, where),
        )


@dataclass(frozen=True)
class RunPlan:
    run_id: str
    resolved_tasks: list[ResolvedTask]
    estimated_cost_usd: float
    estimated_wall_clock_s: int
    node_requirements: NodeRequirements
    budget_ok: bool
    warnings: list[str] = field(default_factory=list)
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"run plan: unsupported schema_version {self.schema_version}")
        if not self.resolved_tasks:
            raise ContractError("run_plan.resolved_tasks: must not be empty")
        object.__setattr__(self, "estimated_cost_usd", float(self.estimated_cost_usd))
        if self.estimated_cost_usd < 0 or self.estimated_wall_clock_s < 0:
            raise ContractError("run_plan: estimates must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "resolved_tasks": [t.to_dict() for t in self.resolved_tasks],
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_wall_clock_s": self.estimated_wall_clock_s,
            "node_requirements": self.node_requirements.to_dict(),
            "budget_ok": self.budget_ok,
            "warnings": list(self.warnings),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "run_plan") -> "RunPlan":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "run_id",
                "resolved_tasks",
                "estimated_cost_usd",
                "estimated_wall_clock_s",
                "node_requirements",
                "budget_ok",
                "warnings",
            },
            where,
        )
        return cls(
            run_id=req_str(data, "run_id", where),
            resolved_tasks=[
                ResolvedTask.from_dict(item, f"{where}.resolved_tasks[{i}]")
                for i, item in enumerate(req_list(data, "resolved_tasks", where))
            ],
            estimated_cost_usd=req_number(data, "estimated_cost_usd", where),
            estimated_wall_clock_s=req_int(data, "estimated_wall_clock_s", where),
            node_requirements=NodeRequirements.from_dict(
                req_dict(data, "node_requirements", where), f"{where}.node_requirements"
            ),
            budget_ok=req_bool(data, "budget_ok", where),
            warnings=[str(w) for w in opt_list(data, "warnings", where)],
        )
