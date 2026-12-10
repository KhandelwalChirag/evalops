"""Benchy domain contracts.

Every persisted/top-level object has ``schema_version`` and round-trips through
JSON. Immutable measurements (manifest, benchmark version, run spec) are
content-addressed; a change is a new object, never an edit.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional

from benchy import SCHEMA_VERSION
from benchy.costing import (
    CostStatus,
    normalize_status,
    observed_cost_status,
    price_status,
)
from benchy.hashing import canonical_json, now, sha256_json
from benchy.ids import new_id
from benchy.states import (
    ActionStatus,
    ActionType,
    AgentRunStatus,
    FailureClass,
    LeaseStatus,
    ManifestStatus,
    RunStatus,
    TrialState,
    Verdict,
)


def _dict(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{where}: expected an object")
    return dict(value)


def _list(value: Any, where: str) -> list[Any]:
    if value is None:
        return []
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{where}: expected a list")
    return list(value)


def _str(value: Any, where: str, default: str = "") -> str:
    if value is None:
        return default
    if not isinstance(value, str):
        raise ValueError(f"{where}: expected a string")
    return value


def _num(value: Any, where: str, default: float = 0.0) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{where}: expected a number")
    return float(value)


def _int(value: Any, where: str, default: int = 0) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{where}: expected an integer")
    return int(value)


# ---------------------------------------------------------------------------
# Project / source
# ---------------------------------------------------------------------------


@dataclass
class Project:
    project_id: str
    name: str
    created_at: float = field(default_factory=now)
    settings: dict[str, Any] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def create(cls, name: str, **settings: Any) -> "Project":
        return cls(project_id=new_id("proj"), name=name or "default", settings=dict(settings))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "name": self.name,
            "created_at": self.created_at,
            "settings": dict(self.settings),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Project":
        return cls(
            project_id=_str(data.get("project_id"), "project_id"),
            name=_str(data.get("name"), "name", "default"),
            created_at=_num(data.get("created_at"), "created_at", now()),
            settings=_dict(data.get("settings"), "settings"),
        )


@dataclass
class SourceRepo:
    source_id: str
    project_id: str
    repo_url: str
    commit: str
    subdir: str = "."
    license: str = ""
    tree_hash: str = ""
    local_path: str = ""
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "source_id": self.source_id,
            "project_id": self.project_id,
            "repo_url": self.repo_url,
            "commit": self.commit,
            "subdir": self.subdir,
            "license": self.license,
            "tree_hash": self.tree_hash,
            "local_path": self.local_path,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "SourceRepo":
        return cls(
            source_id=_str(data.get("source_id"), "source_id"),
            project_id=_str(data.get("project_id"), "project_id"),
            repo_url=_str(data.get("repo_url"), "repo_url"),
            commit=_str(data.get("commit"), "commit"),
            subdir=_str(data.get("subdir"), "subdir", "."),
            license=_str(data.get("license"), "license"),
            tree_hash=_str(data.get("tree_hash"), "tree_hash"),
            local_path=_str(data.get("local_path"), "local_path"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------


@dataclass
class TaskDef:
    task_id: str
    benchmark_version_id: str
    instruction: str
    environment: dict[str, Any] = field(default_factory=dict)
    verification: dict[str, Any] = field(default_factory=dict)
    resources: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    fingerprint: str = ""
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not self.fingerprint:
            self.fingerprint = sha256_json(self.fingerprint_payload())

    @property
    def verifier_mode(self) -> str:
        return str(self.verification.get("mode", "patch"))

    def fingerprint_payload(self) -> dict[str, Any]:
        """Task content only; the version id is assigned after the digest."""
        return {
            "schema_version": self.schema_version,
            "task_id": self.task_id,
            "instruction": self.instruction,
            "environment": dict(self.environment),
            "verification": {
                key: value
                for key, value in self.verification.items()
                if key in {"mode", "copy_paths", "command", "timeout_s"}
            },
            "resources": dict(self.resources),
            "metadata": {k: v for k, v in self.metadata.items() if not k.startswith("_")},
        }

    def public_payload(self) -> dict[str, Any]:
        """What the agent may know. Gold/verifier internals are excluded."""
        payload = self.fingerprint_payload()
        payload["benchmark_version_id"] = self.benchmark_version_id
        return payload

    def to_dict(self) -> dict[str, Any]:
        payload = self.public_payload()
        payload["verification"] = dict(self.verification)
        payload["fingerprint"] = self.fingerprint
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TaskDef":
        return cls(
            task_id=_str(data.get("task_id"), "task.task_id"),
            benchmark_version_id=_str(data.get("benchmark_version_id"), "task.benchmark_version_id"),
            instruction=_str(data.get("instruction"), "task.instruction"),
            environment=_dict(data.get("environment"), "task.environment"),
            verification=_dict(data.get("verification"), "task.verification"),
            resources=_dict(data.get("resources"), "task.resources"),
            metadata=_dict(data.get("metadata"), "task.metadata"),
            fingerprint=_str(data.get("fingerprint"), "task.fingerprint"),
        )


@dataclass
class Benchmark:
    benchmark_id: str
    project_id: str
    name: str
    version: str
    source: str
    license: str
    description: str = ""
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "benchmark_id": self.benchmark_id,
            "project_id": self.project_id,
            "name": self.name,
            "version": self.version,
            "source": self.source,
            "license": self.license,
            "description": self.description,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Benchmark":
        return cls(
            benchmark_id=_str(data.get("benchmark_id"), "benchmark_id"),
            project_id=_str(data.get("project_id"), "project_id"),
            name=_str(data.get("name"), "name"),
            version=_str(data.get("version"), "version"),
            source=_str(data.get("source"), "source"),
            license=_str(data.get("license"), "license"),
            description=_str(data.get("description"), "description"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


@dataclass
class BenchmarkVersion:
    benchmark_version_id: str
    benchmark_id: str
    version: str
    digest: str
    verifier_mode: str
    tasks: list[TaskDef] = field(default_factory=list)
    requirements: dict[str, Any] = field(default_factory=dict)
    provenance: dict[str, Any] = field(default_factory=dict)
    health: str = "unknown"  # healthy | broken | unknown
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        self.tasks = sorted(self.tasks, key=lambda t: t.task_id)
        if not self.digest:
            self.digest = sha256_json(
                {
                    "benchmark_id": self.benchmark_id,
                    "version": self.version,
                    "verifier_mode": self.verifier_mode,
                    "tasks": [
                        {"task_id": t.task_id, "fingerprint": t.fingerprint}
                        for t in self.tasks
                    ],
                    "provenance": self.provenance,
                }
            )
        if not self.benchmark_version_id:
            self.benchmark_version_id = f"bmkv_{self.digest[:12]}"
        self.tasks = [
            replace(task, benchmark_version_id=self.benchmark_version_id)
            for task in self.tasks
        ]

    @property
    def task_ids(self) -> list[str]:
        return [t.task_id for t in self.tasks]

    def select(self, task_ids: Optional[list[str]] = None) -> list[TaskDef]:
        if task_ids is None:
            return list(self.tasks)
        wanted = set(task_ids)
        unknown = wanted - set(self.task_ids)
        if unknown:
            raise ValueError(f"unknown task ids: {sorted(unknown)}")
        return [t for t in self.tasks if t.task_id in wanted]

    def to_dict(self, include_tasks: bool = True) -> dict[str, Any]:
        payload = {
            "schema_version": self.schema_version,
            "benchmark_version_id": self.benchmark_version_id,
            "benchmark_id": self.benchmark_id,
            "version": self.version,
            "digest": self.digest,
            "verifier_mode": self.verifier_mode,
            "requirements": dict(self.requirements),
            "provenance": dict(self.provenance),
            "health": self.health,
            "task_count": len(self.tasks),
            "created_at": self.created_at,
        }
        if include_tasks:
            payload["tasks"] = [t.to_dict() for t in self.tasks]
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "BenchmarkVersion":
        return cls(
            benchmark_version_id=_str(data.get("benchmark_version_id"), "benchmark_version_id"),
            benchmark_id=_str(data.get("benchmark_id"), "benchmark_id"),
            version=_str(data.get("version"), "version"),
            digest=_str(data.get("digest"), "digest"),
            verifier_mode=_str(data.get("verifier_mode"), "verifier_mode", "patch"),
            tasks=[TaskDef.from_dict(t) for t in _list(data.get("tasks"), "tasks")],
            requirements=_dict(data.get("requirements"), "requirements"),
            provenance=_dict(data.get("provenance"), "provenance"),
            health=_str(data.get("health"), "health", "unknown"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


@dataclass
class ModelInfo:
    model_id: str
    label: str
    context_length: int = 200000
    tools: bool = True
    reasoning: bool = False
    tags: list[str] = field(default_factory=list)
    pricing: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "label": self.label,
            "context_length": self.context_length,
            "tools": self.tools,
            "reasoning": self.reasoning,
            "tags": list(self.tags),
            "pricing": dict(self.pricing),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ModelInfo":
        return cls(
            model_id=_str(data.get("model_id"), "model_id"),
            label=_str(data.get("label"), "label", _str(data.get("model_id"), "model_id")),
            context_length=_int(data.get("context_length"), "context_length", 200000),
            tools=bool(data.get("tools", True)),
            reasoning=bool(data.get("reasoning", False)),
            tags=[str(t) for t in _list(data.get("tags"), "tags")],
            pricing=_dict(data.get("pricing"), "pricing"),
        )


@dataclass
class ModelEndpoint:
    endpoint_id: str
    project_id: str
    provider: str
    base_url: str
    api_key_ref: str
    label: str
    models: list[ModelInfo] = field(default_factory=list)
    pricing: dict[str, Any] = field(default_factory=dict)
    rate_limits: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self, reveal_key: bool = False) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "endpoint_id": self.endpoint_id,
            "project_id": self.project_id,
            "provider": self.provider,
            "base_url": self.base_url,
            "api_key_ref": self.api_key_ref,
            "key_present": self.api_key_ref != "",
            "label": self.label,
            "models": [m.to_dict() for m in self.models],
            "pricing": dict(self.pricing),
            "rate_limits": dict(self.rate_limits),
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ModelEndpoint":
        return cls(
            endpoint_id=_str(data.get("endpoint_id"), "endpoint_id"),
            project_id=_str(data.get("project_id"), "project_id"),
            provider=_str(data.get("provider"), "provider"),
            base_url=_str(data.get("base_url"), "base_url"),
            api_key_ref=_str(data.get("api_key_ref"), "api_key_ref"),
            label=_str(data.get("label"), "label"),
            models=[ModelInfo.from_dict(m) for m in _list(data.get("models"), "models")],
            pricing=_dict(data.get("pricing"), "pricing"),
            rate_limits=_dict(data.get("rate_limits"), "rate_limits"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


@dataclass
class ModelRef:
    """A resolved model arm: endpoint + model + the price used for this run."""

    endpoint_id: str
    model_id: str
    label: str = ""
    price_known: bool = False
    input_per_1m: float = 0.0
    output_per_1m: float = 0.0
    pricing_source: str = "unknown"
    provider: str = ""
    base_url: str = ""
    api_key_ref: str = ""

    @property
    def cost_status(self) -> str:
        """Price truth for this frozen arm (KNOWN / KNOWN_FREE / UNKNOWN)."""
        return price_status(
            self.price_known, self.input_per_1m, self.output_per_1m
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "endpoint_id": self.endpoint_id,
            "model_id": self.model_id,
            "label": self.label or self.model_id,
            "price_known": self.price_known,
            "cost_status": self.cost_status,
            "input_per_1m": self.input_per_1m,
            "output_per_1m": self.output_per_1m,
            "pricing_source": self.pricing_source,
            "provider": self.provider,
            "base_url": self.base_url,
            "api_key_ref": self.api_key_ref,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "ModelRef":
        return cls(
            endpoint_id=_str(data.get("endpoint_id"), "endpoint_id"),
            model_id=_str(data.get("model_id"), "model_id"),
            label=_str(data.get("label"), "label"),
            price_known=bool(data.get("price_known", False)),
            input_per_1m=_num(data.get("input_per_1m"), "input_per_1m"),
            output_per_1m=_num(data.get("output_per_1m"), "output_per_1m"),
            pricing_source=_str(data.get("pricing_source"), "pricing_source", "unknown"),
            provider=_str(data.get("provider"), "provider"),
            base_url=_str(data.get("base_url"), "base_url"),
            api_key_ref=_str(data.get("api_key_ref"), "api_key_ref"),
        )


# ---------------------------------------------------------------------------
# Run specification and plan
# ---------------------------------------------------------------------------


@dataclass
class Budget:
    max_usd: Optional[float] = 5.0
    max_prompt_tokens: int = 2_000_000
    max_completion_tokens: int = 200_000
    max_wall_clock_s: int = 3600
    # Per-run per-trial timeout override. None preserves the task/manifest
    # resolution path; the value is still clamped by max_wall_clock_s and the
    # runtime ceiling, so a run cannot authorize an unbounded trial.
    trial_timeout_s: Optional[int] = None

    def __post_init__(self) -> None:
        if self.max_usd is not None:
            self.max_usd = float(self.max_usd)
            if self.max_usd < 0:
                raise ValueError("budget.max_usd must be non-negative")
        if self.max_prompt_tokens < 0 or self.max_completion_tokens < 0:
            raise ValueError("budget token caps must be non-negative")
        if self.max_wall_clock_s <= 0:
            raise ValueError("budget.max_wall_clock_s must be positive")
        if self.trial_timeout_s is not None:
            self.trial_timeout_s = int(self.trial_timeout_s)
            if self.trial_timeout_s <= 0:
                raise ValueError("budget.trial_timeout_s must be positive")

    def to_dict(self) -> dict[str, Any]:
        payload = {
            "max_usd": self.max_usd,
            "max_prompt_tokens": self.max_prompt_tokens,
            "max_completion_tokens": self.max_completion_tokens,
            "max_wall_clock_s": self.max_wall_clock_s,
        }
        # Omit the override when unset so existing run specs keep their digest.
        if self.trial_timeout_s is not None:
            payload["trial_timeout_s"] = self.trial_timeout_s
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Budget":
        value = data.get("max_usd", 5.0)
        override = data.get("trial_timeout_s")
        return cls(
            max_usd=None if value is None else _num(value, "budget.max_usd"),
            max_prompt_tokens=_int(data.get("max_prompt_tokens"), "max_prompt_tokens", 2_000_000),
            max_completion_tokens=_int(
                data.get("max_completion_tokens"), "max_completion_tokens", 200_000
            ),
            max_wall_clock_s=_int(data.get("max_wall_clock_s"), "max_wall_clock_s", 3600),
            trial_timeout_s=(
                None if override is None else _int(override, "budget.trial_timeout_s", 0)
            ),
        )


@dataclass
class Concurrency:
    max_trials: int = 2
    max_per_node: int = 2

    def to_dict(self) -> dict[str, Any]:
        return {"max_trials": self.max_trials, "max_per_node": self.max_per_node}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Concurrency":
        max_trials = max(1, _int(data.get("max_trials"), "max_trials", 2))
        max_per_node = max(1, _int(data.get("max_per_node"), "max_per_node", 2))
        return cls(max_trials=max_trials, max_per_node=max_per_node)


@dataclass
class Retries:
    max_infra: int = 2
    max_verifier: int = 1

    def to_dict(self) -> dict[str, Any]:
        return {"max_infra": self.max_infra, "max_verifier": self.max_verifier}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Retries":
        return cls(
            max_infra=max(0, _int(data.get("max_infra"), "max_infra", 2)),
            max_verifier=max(0, _int(data.get("max_verifier"), "max_verifier", 1)),
        )


@dataclass
class VerificationPolicy:
    repeats: int = 2
    health_repeats: int = 3
    on_disagreement: str = "exclude"

    def __post_init__(self) -> None:
        if self.repeats < 1:
            raise ValueError("verification.repeats must be at least 1")
        if self.on_disagreement not in {"exclude", "majority"}:
            raise ValueError("verification.on_disagreement must be exclude or majority")

    def to_dict(self) -> dict[str, Any]:
        return {
            "repeats": self.repeats,
            "health_repeats": self.health_repeats,
            "on_disagreement": self.on_disagreement,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "VerificationPolicy":
        return cls(
            repeats=max(1, _int(data.get("repeats"), "repeats", 2)),
            health_repeats=max(1, _int(data.get("health_repeats"), "health_repeats", 3)),
            on_disagreement=_str(data.get("on_disagreement"), "on_disagreement", "exclude"),
        )


@dataclass(frozen=True)
class Arm:
    benchmark_version_id: str
    model: ModelRef

    def to_dict(self) -> dict[str, Any]:
        return {
            "benchmark_version_id": self.benchmark_version_id,
            "model": self.model.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Arm":
        return cls(
            benchmark_version_id=_str(data.get("benchmark_version_id"), "arm.benchmark_version_id"),
            model=ModelRef.from_dict(_dict(data.get("model"), "arm.model")),
        )


@dataclass
class RunSpec:
    project_id: str
    harness_manifest_id: str
    arms: list[Arm]
    task_ids: list[str]
    trials_per_task: int = 1
    budget: Budget = field(default_factory=Budget)
    concurrency: Concurrency = field(default_factory=Concurrency)
    retries: Retries = field(default_factory=Retries)
    verification: VerificationPolicy = field(default_factory=VerificationPolicy)
    run_id: str = ""
    baseline_run_id: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    idempotency_key: str = ""
    spec_hash: str = ""
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not self.project_id:
            raise ValueError("run_spec.project_id is required")
        if not self.harness_manifest_id:
            raise ValueError("run_spec.harness_manifest_id is required")
        if not self.arms:
            raise ValueError("run_spec.arms: at least one arm is required")
        if self.trials_per_task < 1:
            raise ValueError("run_spec.trials_per_task must be at least 1")
        self.task_ids = sorted(set(str(t) for t in self.task_ids))
        if not self.task_ids:
            raise ValueError("run_spec.task_ids: at least one task is required")
        if self.spec_hash and self.spec_hash != self.digest():
            raise ValueError("run_spec.spec_hash does not match the measurement")

    def measurement_payload(self) -> dict[str, Any]:
        # ``cost_status`` is derived from the frozen price fields. Keep it in
        # the public spec but out of the measurement digest so adding a derived
        # status never invalidates an already-stored run spec.
        arms = []
        for arm in self.arms:
            payload = arm.to_dict()
            payload["model"].pop("cost_status", None)
            arms.append(payload)
        return {
            "schema_version": self.schema_version,
            "project_id": self.project_id,
            "harness_manifest_id": self.harness_manifest_id,
            "arms": arms,
            "task_ids": self.task_ids,
            "trials_per_task": self.trials_per_task,
            "budget": self.budget.to_dict(),
            "concurrency": self.concurrency.to_dict(),
            "retries": self.retries.to_dict(),
            "verification": self.verification.to_dict(),
            "baseline_run_id": self.baseline_run_id,
            "metadata": self.metadata,
        }

    def digest(self) -> str:
        return sha256_json(self.measurement_payload())

    def seal(self) -> "RunSpec":
        if not self.run_id:
            raise ValueError("run_spec.run_id is required before sealing")
        return replace(self, spec_hash=self.digest())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "project_id": self.project_id,
            "harness_manifest_id": self.harness_manifest_id,
            "arms": [a.to_dict() for a in self.arms],
            "task_ids": list(self.task_ids),
            "trials_per_task": self.trials_per_task,
            "budget": self.budget.to_dict(),
            "concurrency": self.concurrency.to_dict(),
            "retries": self.retries.to_dict(),
            "verification": self.verification.to_dict(),
            "baseline_run_id": self.baseline_run_id,
            "metadata": dict(self.metadata),
            "idempotency_key": self.idempotency_key,
            "spec_hash": self.spec_hash,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RunSpec":
        return cls(
            project_id=_str(data.get("project_id"), "project_id"),
            harness_manifest_id=_str(data.get("harness_manifest_id"), "harness_manifest_id"),
            arms=[Arm.from_dict(a) for a in _list(data.get("arms"), "arms")],
            task_ids=[str(t) for t in _list(data.get("task_ids"), "task_ids")],
            trials_per_task=_int(data.get("trials_per_task"), "trials_per_task", 1),
            budget=Budget.from_dict(_dict(data.get("budget"), "budget")),
            concurrency=Concurrency.from_dict(_dict(data.get("concurrency"), "concurrency")),
            retries=Retries.from_dict(_dict(data.get("retries"), "retries")),
            verification=VerificationPolicy.from_dict(
                _dict(data.get("verification"), "verification")
            ),
            run_id=_str(data.get("run_id"), "run_id"),
            baseline_run_id=(data.get("baseline_run_id") or None),
            metadata=_dict(data.get("metadata"), "metadata"),
            idempotency_key=_str(data.get("idempotency_key"), "idempotency_key"),
            spec_hash=_str(data.get("spec_hash"), "spec_hash"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )

    def model_ids(self) -> list[str]:
        return list(dict.fromkeys(arm.model.model_id for arm in self.arms))


@dataclass
class RunPlan:
    run_id: str
    resolved_tasks: list[dict[str, Any]]
    arms: int
    trials: int
    estimated_cost_usd: Optional[float]
    estimated_wall_clock_s: int
    node_requirements: dict[str, Any]
    budget_ok: bool
    cost_status: str = CostStatus.UNKNOWN.value
    warnings: list[str] = field(default_factory=list)
    plan_hash: str = ""
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if not self.plan_hash:
            self.plan_hash = sha256_json(
                {
                    "run_id": self.run_id,
                    "resolved_tasks": self.resolved_tasks,
                    "arms": self.arms,
                    "trials": self.trials,
                    "estimated_cost_usd": self.estimated_cost_usd,
                    "estimated_wall_clock_s": self.estimated_wall_clock_s,
                    "node_requirements": self.node_requirements,
                    "cost_status": self.cost_status,
                    "warnings": self.warnings,
                }
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "resolved_tasks": list(self.resolved_tasks),
            "arms": self.arms,
            "trials": self.trials,
            "estimated_cost_usd": self.estimated_cost_usd,
            "estimated_wall_clock_s": self.estimated_wall_clock_s,
            "node_requirements": dict(self.node_requirements),
            "budget_ok": self.budget_ok,
            "cost_status": normalize_status(self.cost_status),
            "warnings": list(self.warnings),
            "plan_hash": self.plan_hash,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "RunPlan":
        return cls(
            run_id=_str(data.get("run_id"), "run_id"),
            resolved_tasks=[dict(t) for t in _list(data.get("resolved_tasks"), "resolved_tasks")],
            arms=_int(data.get("arms"), "arms", 0),
            trials=_int(data.get("trials"), "trials", 0),
            estimated_cost_usd=(
                None
                if data.get("estimated_cost_usd") is None
                else _num(data.get("estimated_cost_usd"), "estimated_cost_usd")
            ),
            estimated_wall_clock_s=_int(data.get("estimated_wall_clock_s"), "wall_clock", 0),
            node_requirements=_dict(data.get("node_requirements"), "node_requirements"),
            budget_ok=bool(data.get("budget_ok", False)),
            cost_status=normalize_status(data.get("cost_status")),
            warnings=[str(w) for w in _list(data.get("warnings"), "warnings")],
            plan_hash=_str(data.get("plan_hash"), "plan_hash"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


# ---------------------------------------------------------------------------
# Run / trial / attempt
# ---------------------------------------------------------------------------


@dataclass
class Run:
    run_id: str
    project_id: str
    status: RunStatus
    spec: RunSpec
    plan: Optional[RunPlan] = None
    summary: dict[str, Any] = field(default_factory=dict)
    recovery: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    labels: dict[str, str] = field(default_factory=dict)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "run_id": self.run_id,
            "project_id": self.project_id,
            "status": self.status.value,
            "spec": self.spec.to_dict(),
            "spec_hash": self.spec.spec_hash,
            "plan": self.plan.to_dict() if self.plan else None,
            "summary": dict(self.summary),
            "recovery": dict(self.recovery),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "labels": dict(self.labels),
        }


# -- measurement provenance --------------------------------------------------
#
# A fixture arm exercises the whole pipeline (gateway, sandbox, verifier,
# evidence) with a deterministic local model. It is not a model measurement and
# `ops/NORTH_STAR.md` excludes it from every count, so the report has to say so
# — otherwise one unlabelled count roughly doubles when half the store is
# fixture runs. The marker is derived from the *recorded arm*, never from a task
# label, a card, or a run id: a renamed task cannot turn a fixture into a
# measurement, and a measurement-looking id cannot hide one.
FIXTURE_PROVIDER = "benchy-fake"
FIXTURE_ENDPOINT_ID = "mep_benchy_fake"
FIXTURE_BASE_URL_PREFIX = "fake://"

# Run-metadata stamps that outrank the arm provider: a planted self-test probe
# and a demo are not measurements even when their arms are real model ids.
NON_MEASUREMENT_KINDS = frozenset({"fixture", "planted", "demo", "mixed"})


def is_fixture_model(model: ModelRef) -> bool:
    """True when this arm's model is the deterministic fixture."""

    return bool(
        str(model.provider or "") == FIXTURE_PROVIDER
        or str(model.endpoint_id or "") == FIXTURE_ENDPOINT_ID
        or str(model.base_url or "").startswith(FIXTURE_BASE_URL_PREFIX)
    )


def run_provenance(run: "Run") -> dict[str, Any]:
    """What produced this run's numbers: a model, a fixture, a probe, or a demo.

    ``measurement`` is true only for a run whose every arm is a real model and
    whose spec carries no non-measurement stamp, so the flag cannot drift from
    the reason printed next to it.
    """

    metadata = dict(run.spec.metadata or {})
    declared = str(metadata.get("kind") or "").strip().lower()
    if declared in NON_MEASUREMENT_KINDS:
        return {"kind": declared, "measurement": False, "basis": "run-metadata"}
    if metadata.get("demo") is True:
        # Runs created before ``metadata.kind`` was stamped.
        return {"kind": "demo", "measurement": False, "basis": "run-metadata"}
    arms = list(run.spec.arms)
    fixture_arms = [arm for arm in arms if is_fixture_model(arm.model)]
    if fixture_arms and len(fixture_arms) == len(arms):
        return {"kind": "fixture", "measurement": False, "basis": "arm-provider"}
    if fixture_arms:
        return {"kind": "mixed", "measurement": False, "basis": "arm-provider"}
    return {"kind": "model", "measurement": True, "basis": "arm-provider"}


@dataclass
class Trial:
    trial_id: str
    run_id: str
    task_id: str
    model_id: str
    trial_index: int
    benchmark_version_id: str = ""
    state: TrialState = TrialState.PENDING
    verdict: Optional[Verdict] = None
    failure_class: FailureClass = FailureClass.NONE
    excluded: bool = False
    exclude_reason: str = ""
    attempts: int = 0
    cost_usd: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_s: float = 0.0
    env_digest: str = ""
    manifest_hash: str = ""
    evidence: dict[str, str] = field(default_factory=dict)
    verification: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    updated_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    @property
    def model_label(self) -> str:
        return self.model_id

    @property
    def cost_status(self) -> str:
        """Observed cost truth for this trial's gateway ledger."""
        gateway = (self.verification or {}).get("gateway") or {}
        fallback = normalize_status(
            gateway.get("cost_status"),
            default=(
                CostStatus.KNOWN.value
                if gateway.get("price_known") is True
                else CostStatus.UNKNOWN.value
            ),
        )
        return observed_cost_status(
            calls=int(gateway.get("calls", 0) or 0),
            unknown_price_calls=int(gateway.get("unknown_price_calls", 0) or 0),
            unknown_usage_calls=int(gateway.get("unknown_usage_calls", 0) or 0),
            cost_usd=float(self.cost_usd or 0.0),
            fallback=fallback,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "trial_id": self.trial_id,
            "run_id": self.run_id,
            "task_id": self.task_id,
            "model_id": self.model_id,
            "trial_index": self.trial_index,
            "benchmark_version_id": self.benchmark_version_id,
            "state": self.state.value,
            "verdict": self.verdict.value if self.verdict else None,
            "failure_class": self.failure_class.value,
            "excluded": self.excluded,
            "exclude_reason": self.exclude_reason,
            "attempts": self.attempts,
            "cost_usd": round(self.cost_usd, 6),
            "cost_status": self.cost_status,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "duration_s": round(self.duration_s, 3),
            "env_digest": self.env_digest,
            "manifest_hash": self.manifest_hash,
            "evidence": dict(self.evidence),
            "verification": dict(self.verification),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Trial":
        verdict = data.get("verdict")
        return cls(
            trial_id=_str(data.get("trial_id"), "trial_id"),
            run_id=_str(data.get("run_id"), "run_id"),
            task_id=_str(data.get("task_id"), "task_id"),
            model_id=_str(data.get("model_id"), "model_id"),
            trial_index=_int(data.get("trial_index"), "trial_index", 1),
            benchmark_version_id=_str(data.get("benchmark_version_id"), "benchmark_version_id"),
            state=TrialState(data.get("state", "PENDING")),
            verdict=Verdict(verdict) if verdict else None,
            failure_class=FailureClass(data.get("failure_class", "NONE")),
            excluded=bool(data.get("excluded", False)),
            exclude_reason=_str(data.get("exclude_reason"), "exclude_reason"),
            attempts=_int(data.get("attempts"), "attempts", 0),
            cost_usd=_num(data.get("cost_usd"), "cost_usd"),
            prompt_tokens=_int(data.get("prompt_tokens"), "prompt_tokens", 0),
            completion_tokens=_int(data.get("completion_tokens"), "completion_tokens", 0),
            duration_s=_num(data.get("duration_s"), "duration_s"),
            env_digest=_str(data.get("env_digest"), "env_digest"),
            manifest_hash=_str(data.get("manifest_hash"), "manifest_hash"),
            evidence=_dict(data.get("evidence"), "evidence"),
            verification=_dict(data.get("verification"), "verification"),
            created_at=_num(data.get("created_at"), "created_at", now()),
            updated_at=_num(data.get("updated_at"), "updated_at", now()),
        )


@dataclass
class Attempt:
    attempt_id: str
    trial_id: str
    attempt: int
    state: str = "PENDING"
    failure_class: FailureClass = FailureClass.NONE
    reason: str = ""
    started_at: float = field(default_factory=now)
    finished_at: Optional[float] = None
    idempotency_key: str = ""
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def create(cls, trial_id: str, attempt: int) -> "Attempt":
        return cls(
            attempt_id=new_id("att"),
            trial_id=trial_id,
            attempt=attempt,
            idempotency_key=f"{trial_id}:{attempt}",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "attempt_id": self.attempt_id,
            "trial_id": self.trial_id,
            "attempt": self.attempt,
            "state": self.state,
            "failure_class": self.failure_class.value,
            "reason": self.reason,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "idempotency_key": self.idempotency_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Attempt":
        return cls(
            attempt_id=_str(data.get("attempt_id"), "attempt_id"),
            trial_id=_str(data.get("trial_id"), "trial_id"),
            attempt=_int(data.get("attempt"), "attempt", 1),
            state=_str(data.get("state"), "state", "PENDING"),
            failure_class=FailureClass(data.get("failure_class", "NONE")),
            reason=_str(data.get("reason"), "reason"),
            started_at=_num(data.get("started_at"), "started_at", now()),
            finished_at=(
                None if data.get("finished_at") is None else _num(data.get("finished_at"), "finished_at")
            ),
            idempotency_key=_str(data.get("idempotency_key"), "idempotency_key"),
        )


@dataclass
class Lease:
    lease_id: str
    trial_id: str
    run_id: str
    node_id: str
    group_id: str
    holder_id: str
    fence: int
    attempt: int = 1
    acquired_at: float = field(default_factory=now)
    heartbeat_at: float = field(default_factory=now)
    expires_at: float = 0.0
    status: LeaseStatus = LeaseStatus.ACTIVE
    schema_version: int = SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.expires_at <= 0:
            self.expires_at = self.heartbeat_at + 60.0

    @property
    def expired(self) -> bool:
        return self.status is LeaseStatus.ACTIVE and now() >= self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "lease_id": self.lease_id,
            "trial_id": self.trial_id,
            "run_id": self.run_id,
            "node_id": self.node_id,
            "group_id": self.group_id,
            "holder_id": self.holder_id,
            "fence": self.fence,
            "attempt": self.attempt,
            "acquired_at": self.acquired_at,
            "heartbeat_at": self.heartbeat_at,
            "expires_at": self.expires_at,
            "status": self.status.value,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Lease":
        return cls(
            lease_id=_str(data.get("lease_id"), "lease_id"),
            trial_id=_str(data.get("trial_id"), "trial_id"),
            run_id=_str(data.get("run_id"), "run_id"),
            node_id=_str(data.get("node_id"), "node_id"),
            group_id=_str(data.get("group_id"), "group_id"),
            holder_id=_str(data.get("holder_id"), "holder_id"),
            fence=_int(data.get("fence"), "fence", 1),
            attempt=_int(data.get("attempt"), "attempt", 1),
            acquired_at=_num(data.get("acquired_at"), "acquired_at", now()),
            heartbeat_at=_num(data.get("heartbeat_at"), "heartbeat_at", now()),
            expires_at=_num(data.get("expires_at"), "expires_at"),
            status=LeaseStatus(data.get("status", "ACTIVE")),
        )


@dataclass
class Checkpoint:
    checkpoint_id: str
    trial_id: str
    run_id: str
    attempt: int
    env_digest: str
    manifest_hash: str
    kind: str
    state: dict[str, Any]
    workspace: dict[str, Any] = field(default_factory=dict)
    resume_mode: str = "none"
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def create(
        cls,
        *,
        trial_id: str,
        run_id: str,
        attempt: int,
        env_digest: str,
        manifest_hash: str,
        kind: str,
        state: dict[str, Any],
        workspace: Optional[dict[str, Any]] = None,
        resume_mode: str = "none",
    ) -> "Checkpoint":
        identity = {
            "trial_id": trial_id,
            "run_id": run_id,
            "attempt": attempt,
            "env_digest": env_digest,
            "manifest_hash": manifest_hash,
            "kind": kind,
            "state": state,
            "workspace": workspace or {},
            "resume_mode": resume_mode,
        }
        return cls(
            checkpoint_id=f"ckpt_{sha256_json(identity)[:12]}",
            trial_id=trial_id,
            run_id=run_id,
            attempt=attempt,
            env_digest=env_digest,
            manifest_hash=manifest_hash,
            kind=kind,
            state=dict(state),
            workspace=dict(workspace or {}),
            resume_mode=resume_mode,
        )

    def compatibility_error(self, env_digest: str, manifest_hash: str) -> str:
        if env_digest != self.env_digest:
            return "environment digest changed or is unverifiable; checkpoint is from a different recipe"
        if manifest_hash != self.manifest_hash:
            return "harness manifest changed; checkpoint is from a different harness"
        return ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "checkpoint_id": self.checkpoint_id,
            "trial_id": self.trial_id,
            "run_id": self.run_id,
            "attempt": self.attempt,
            "env_digest": self.env_digest,
            "manifest_hash": self.manifest_hash,
            "kind": self.kind,
            "state": dict(self.state),
            "workspace": dict(self.workspace),
            "resume_mode": self.resume_mode,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Checkpoint":
        return cls(
            checkpoint_id=_str(data.get("checkpoint_id"), "checkpoint_id"),
            trial_id=_str(data.get("trial_id"), "trial_id"),
            run_id=_str(data.get("run_id"), "run_id"),
            attempt=_int(data.get("attempt"), "attempt", 1),
            env_digest=_str(data.get("env_digest"), "env_digest"),
            manifest_hash=_str(data.get("manifest_hash"), "manifest_hash"),
            kind=_str(data.get("kind"), "kind", "TRIAL_BOUNDARY"),
            state=_dict(data.get("state"), "state"),
            workspace=_dict(data.get("workspace"), "workspace"),
            resume_mode=_str(data.get("resume_mode"), "resume_mode", "none"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


# ---------------------------------------------------------------------------
# Actions, events, artifacts
# ---------------------------------------------------------------------------


@dataclass
class Action:
    action_id: str
    run_id: str
    type: ActionType
    actor: dict[str, str]
    reason: str
    status: ActionStatus = ActionStatus.PROPOSED
    trial_id: Optional[str] = None
    task_id: Optional[str] = None
    payload: dict[str, Any] = field(default_factory=dict)
    result: Optional[dict[str, Any]] = None
    evidence_refs: list[str] = field(default_factory=list)
    episode_id: str = ""
    idempotency_key: str = ""
    created_at: float = field(default_factory=now)
    updated_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    @classmethod
    def create(
        cls,
        *,
        run_id: str,
        type: ActionType | str,
        actor: str = "system",
        actor_id: str = "guardian",
        reason: str,
        trial_id: Optional[str] = None,
        task_id: Optional[str] = None,
        payload: Optional[dict[str, Any]] = None,
    ) -> "Action":
        action_type = ActionType(type)
        if action_type is ActionType.RETRY_TRIAL:
            action_type = ActionType.RESTART_TRIAL
        return cls(
            action_id=new_id("act"),
            run_id=run_id,
            type=action_type,
            actor={"type": actor, "id": actor_id},
            reason=reason,
            trial_id=trial_id,
            task_id=task_id,
            payload=dict(payload or {}),
            idempotency_key=f"act:{new_id('evt')}",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "action_id": self.action_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "task_id": self.task_id,
            "type": self.type.value,
            "actor": dict(self.actor),
            "reason": self.reason,
            "payload": dict(self.payload),
            "status": self.status.value,
            "result": self.result,
            "evidence_refs": list(self.evidence_refs),
            "episode_id": self.episode_id,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Action":
        return cls(
            action_id=_str(data.get("action_id"), "action_id"),
            run_id=_str(data.get("run_id"), "run_id"),
            type=ActionType(data.get("type", "NONE")),
            actor=_dict(data.get("actor"), "actor"),
            reason=_str(data.get("reason"), "reason"),
            status=ActionStatus(data.get("status", "PROPOSED")),
            trial_id=(data.get("trial_id") or None),
            task_id=(data.get("task_id") or None),
            payload=_dict(data.get("payload"), "payload"),
            result=(dict(data["result"]) if isinstance(data.get("result"), Mapping) else None),
            evidence_refs=[str(x) for x in _list(data.get("evidence_refs"), "evidence_refs")],
            episode_id=_str(data.get("episode_id"), "episode_id"),
            idempotency_key=_str(data.get("idempotency_key"), "idempotency_key"),
            created_at=_num(data.get("created_at"), "created_at", now()),
            updated_at=_num(data.get("updated_at"), "updated_at", now()),
        )


@dataclass
class Event:
    seq: int
    run_id: str
    kind: str
    data: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: new_id("evt"))
    ts: float = field(default_factory=now)
    trial_id: Optional[str] = None
    node_id: Optional[str] = None
    actor: dict[str, str] = field(default_factory=lambda: {"type": "system", "id": "benchy"})
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "seq": self.seq,
            "event_id": self.event_id,
            "ts": self.ts,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "node_id": self.node_id,
            "kind": self.kind,
            "actor": dict(self.actor),
            "data": dict(self.data),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Event":
        return cls(
            seq=_int(data.get("seq"), "seq", 1),
            run_id=_str(data.get("run_id"), "run_id"),
            kind=_str(data.get("kind"), "kind"),
            data=_dict(data.get("data"), "data"),
            event_id=_str(data.get("event_id"), "event_id", new_id("evt")),
            ts=_num(data.get("ts"), "ts", now()),
            trial_id=(data.get("trial_id") or None),
            node_id=(data.get("node_id") or None),
            actor=_dict(data.get("actor"), "actor") or {"type": "system", "id": "benchy"},
        )


@dataclass
class Artifact:
    sha256: str
    name: str
    size: int
    media_type: str = "application/octet-stream"
    created_at: float = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "name": self.name,
            "size": self.size,
            "media_type": self.media_type,
            "created_at": self.created_at,
        }


# ---------------------------------------------------------------------------
# Agents / proposals / gates
# ---------------------------------------------------------------------------


@dataclass
class GateCheck:
    gate_id: str
    required: bool
    status: str  # pass | fail | skip
    detail: str = ""
    evidence: str = ""
    duration_s: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "required": self.required,
            "status": self.status,
            "detail": self.detail,
            "evidence": self.evidence,
            "duration_s": self.duration_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "GateCheck":
        return cls(
            gate_id=_str(data.get("gate_id"), "gate_id"),
            required=bool(data.get("required", True)),
            status=_str(data.get("status"), "status", "skip"),
            detail=_str(data.get("detail"), "detail"),
            evidence=_str(data.get("evidence"), "evidence"),
            duration_s=_num(data.get("duration_s"), "duration_s"),
        )


@dataclass
class AgentStep:
    index: int
    kind: str  # model | tool | decision | budget | proposal | error
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    output: dict[str, Any] = field(default_factory=dict)
    status: str = "ok"
    duration_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    ts: float = field(default_factory=now)

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "name": self.name,
            "input": dict(self.input),
            "output": dict(self.output),
            "status": self.status,
            "duration_s": round(self.duration_s, 3),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "ts": self.ts,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AgentStep":
        return cls(
            index=_int(data.get("index"), "index", 0),
            kind=_str(data.get("kind"), "kind"),
            name=_str(data.get("name"), "name"),
            input=_dict(data.get("input"), "input"),
            output=_dict(data.get("output"), "output"),
            status=_str(data.get("status"), "status", "ok"),
            duration_s=_num(data.get("duration_s"), "duration_s"),
            prompt_tokens=_int(data.get("prompt_tokens"), "prompt_tokens", 0),
            completion_tokens=_int(data.get("completion_tokens"), "completion_tokens", 0),
            cost_usd=_num(data.get("cost_usd"), "cost_usd"),
            ts=_num(data.get("ts"), "ts", now()),
        )


@dataclass
class Proposal:
    proposal_id: str
    agent_run_id: str
    kind: str
    payload: dict[str, Any]
    confidence: float = 0.0
    evidence: list[str] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    status: str = "PROPOSED"
    idempotency_key: str = ""
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "proposal_id": self.proposal_id,
            "agent_run_id": self.agent_run_id,
            "kind": self.kind,
            "payload": dict(self.payload),
            "confidence": self.confidence,
            "evidence": list(self.evidence),
            "unresolved": list(self.unresolved),
            "status": self.status,
            "idempotency_key": self.idempotency_key,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "Proposal":
        return cls(
            proposal_id=_str(data.get("proposal_id"), "proposal_id"),
            agent_run_id=_str(data.get("agent_run_id"), "agent_run_id"),
            kind=_str(data.get("kind"), "kind"),
            payload=_dict(data.get("payload"), "payload"),
            confidence=_num(data.get("confidence"), "confidence"),
            evidence=[str(x) for x in _list(data.get("evidence"), "evidence")],
            unresolved=[str(x) for x in _list(data.get("unresolved"), "unresolved")],
            status=_str(data.get("status"), "status", "PROPOSED"),
            idempotency_key=_str(data.get("idempotency_key"), "idempotency_key"),
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


@dataclass
class AssistantIncident:
    """A proposal-only incident diagnosis produced by the assistant copilot.

    The incident is durable audit evidence, not an executable action. Its
    ``diagnosis.recommended_actions`` are suggestions that a human may translate
    into the existing run-actions API; ``executed_actions`` is always empty.
    """

    incident_id: str
    project_id: str
    run_id: str
    status: str  # PROPOSED | FALLBACK
    mode: str  # assistant | deterministic
    trial_id: Optional[str] = None
    task_id: Optional[str] = None
    request: dict[str, Any] = field(default_factory=dict)
    assistant: dict[str, Any] = field(default_factory=dict)
    context: dict[str, Any] = field(default_factory=dict)
    context_summary: dict[str, Any] = field(default_factory=dict)
    diagnosis: dict[str, Any] = field(default_factory=dict)
    filtered_actions: list[dict[str, Any]] = field(default_factory=list)
    agent_run_id: str = ""
    trace_sha: str = ""
    error: str = ""
    executed_actions: list[str] = field(default_factory=list)
    created_at: float = field(default_factory=now)
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "incident_id": self.incident_id,
            "project_id": self.project_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "task_id": self.task_id,
            "status": self.status,
            "mode": self.mode,
            "proposal_only": True,
            "request": dict(self.request),
            "assistant": dict(self.assistant),
            "context": dict(self.context),
            "context_summary": dict(self.context_summary),
            "diagnosis": dict(self.diagnosis),
            "filtered_actions": [dict(item) for item in self.filtered_actions],
            "agent_run_id": self.agent_run_id,
            "trace_sha": self.trace_sha,
            "error": self.error,
            "executed_actions": list(self.executed_actions),
            "created_at": self.created_at,
        }

    def summary_dict(self) -> dict[str, Any]:
        payload = self.to_dict()
        payload.pop("context", None)
        return payload

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "AssistantIncident":
        return cls(
            incident_id=_str(data.get("incident_id"), "incident_id"),
            project_id=_str(data.get("project_id"), "project_id"),
            run_id=_str(data.get("run_id"), "run_id"),
            status=_str(data.get("status"), "status", "FALLBACK"),
            mode=_str(data.get("mode"), "mode", "deterministic"),
            trial_id=(data.get("trial_id") or None),
            task_id=(data.get("task_id") or None),
            request=_dict(data.get("request"), "request"),
            assistant=_dict(data.get("assistant"), "assistant"),
            context=_dict(data.get("context"), "context"),
            context_summary=_dict(data.get("context_summary"), "context_summary"),
            diagnosis=_dict(data.get("diagnosis"), "diagnosis"),
            filtered_actions=[
                dict(item)
                for item in _list(data.get("filtered_actions"), "filtered_actions")
                if isinstance(item, Mapping)
            ],
            agent_run_id=_str(data.get("agent_run_id"), "agent_run_id"),
            trace_sha=_str(data.get("trace_sha"), "trace_sha"),
            error=_str(data.get("error"), "error"),
            executed_actions=[str(x) for x in _list(data.get("executed_actions"), "executed_actions")],
            created_at=_num(data.get("created_at"), "created_at", now()),
        )


@dataclass
class AgentRun:
    agent_run_id: str
    project_id: str
    kind: str
    status: AgentRunStatus = AgentRunStatus.QUEUED
    spec_name: str = ""
    spec_version: str = "1.0.0"
    model: str = ""
    steps: list[AgentStep] = field(default_factory=list)
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    proposal_id: Optional[str] = None
    trace_sha: str = ""
    error: str = ""
    created_at: float = field(default_factory=now)
    finished_at: Optional[float] = None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "agent_run_id": self.agent_run_id,
            "project_id": self.project_id,
            "kind": self.kind,
            "status": self.status.value,
            "spec_name": self.spec_name,
            "spec_version": self.spec_version,
            "model": self.model,
            "steps": [s.to_dict() for s in self.steps],
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "proposal_id": self.proposal_id,
            "trace_sha": self.trace_sha,
            "error": self.error,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
        }


@dataclass
class HarnessRecord:
    """A manifest draft/frozen record plus the evidence that justifies it."""

    manifest_id: str
    project_id: str
    source_id: str
    status: ManifestStatus
    name: str
    version: str
    content_hash: str
    manifest: dict[str, Any]
    gate_report: Optional[dict[str, Any]] = None
    confidence: float = 0.0
    unresolved: list[str] = field(default_factory=list)
    report_md: str = ""
    engine: str = "process"
    unsupported_reason: str = ""
    created_at: float = field(default_factory=now)
    frozen_at: Optional[float] = None
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_id": self.manifest_id,
            "project_id": self.project_id,
            "source_id": self.source_id,
            "status": self.status.value,
            "name": self.name,
            "version": self.version,
            "content_hash": self.content_hash,
            "manifest": dict(self.manifest),
            "gate_report": self.gate_report,
            "confidence": self.confidence,
            "unresolved": list(self.unresolved),
            "report_md": self.report_md,
            "engine": self.engine,
            "unsupported_reason": self.unsupported_reason,
            "created_at": self.created_at,
            "frozen_at": self.frozen_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "HarnessRecord":
        return cls(
            manifest_id=_str(data.get("manifest_id"), "manifest_id"),
            project_id=_str(data.get("project_id"), "project_id"),
            source_id=_str(data.get("source_id"), "source_id"),
            status=ManifestStatus(data.get("status", "draft")),
            name=_str(data.get("name"), "name"),
            version=_str(data.get("version"), "version"),
            content_hash=_str(data.get("content_hash"), "content_hash"),
            manifest=_dict(data.get("manifest"), "manifest"),
            gate_report=(
                dict(data["gate_report"])
                if isinstance(data.get("gate_report"), Mapping)
                else None
            ),
            confidence=_num(data.get("confidence"), "confidence"),
            unresolved=[str(x) for x in _list(data.get("unresolved"), "unresolved")],
            report_md=_str(data.get("report_md"), "report_md"),
            engine=_str(data.get("engine"), "engine", "process"),
            unsupported_reason=_str(data.get("unsupported_reason"), "unsupported_reason"),
            created_at=_num(data.get("created_at"), "created_at", now()),
            frozen_at=(
                None if data.get("frozen_at") is None else _num(data.get("frozen_at"), "frozen_at")
            ),
        )


@dataclass
class SandboxGroupRecord:
    group_id: str
    run_id: str
    trial_id: str
    recipe_id: str
    node_id: str
    purpose: str
    state: str
    driver: str = ""
    stats: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=now)
    destroyed_at: Optional[float] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "run_id": self.run_id,
            "trial_id": self.trial_id,
            "recipe_id": self.recipe_id,
            "node_id": self.node_id,
            "purpose": self.purpose,
            "state": self.state,
            "driver": self.driver,
            "stats": dict(self.stats),
            "created_at": self.created_at,
            "destroyed_at": self.destroyed_at,
        }
