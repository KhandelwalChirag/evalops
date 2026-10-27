"""EnvironmentRecipe: task environment + harness overlay + execution policy.

A recipe is frozen and content-addressed. The task environment is owned by the
benchmark; the harness overlay is owned by the customer; the policy is owned by
the run. Repairs create a new recipe, never mutate this one.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional

from evalops.contracts.base import (
    ContractError,
    check_schema,
    is_hex64,
    normalize_digest,
    opt_bool,
    opt_dict,
    opt_int,
    opt_list,
    opt_number,
    opt_str,
    reject_unknown,
    req_dict,
    req_str,
    require_prefix,
)
from evalops.contracts.harness import (
    Artifacts,
    Entrypoint,
    HarnessManifest,
    Install,
    Resources,
)
from evalops.core.hashing import hash_json


VERIFICATION_MODES = frozenset({"patch", "artifact"})
NETWORK_MODES = frozenset({"none", "egress-allowlist", "full"})


@dataclass(frozen=True)
class ImageSpec:
    base: Optional[str] = None
    dockerfile: Optional[str] = None
    build_context: Optional[str] = None
    image_tag: Optional[str] = None

    def __post_init__(self) -> None:
        if bool(self.base) == bool(self.dockerfile):
            raise ContractError("image: declare exactly one of base or dockerfile")
        if self.dockerfile and not self.build_context:
            raise ContractError("image.build_context: required when dockerfile is set")

    def to_dict(self) -> dict[str, Any]:
        return {
            "base": self.base,
            "dockerfile": self.dockerfile,
            "build_context": self.build_context,
            "image_tag": self.image_tag,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "image") -> "ImageSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"base", "dockerfile", "build_context", "image_tag"}, where)
        return cls(
            base=(data.get("base") or None),
            dockerfile=(data.get("dockerfile") or None),
            build_context=(data.get("build_context") or None),
            image_tag=(data.get("image_tag") or None),
        )


@dataclass(frozen=True)
class SetupStep:
    command: str
    timeout_s: int = 600

    def __post_init__(self) -> None:
        if not self.command:
            raise ContractError("setup.command: must not be empty")
        if self.timeout_s <= 0:
            raise ContractError("setup.timeout_s: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {"command": self.command, "timeout_s": self.timeout_s}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "setup[]") -> "SetupStep":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"command", "timeout_s"}, where)
        return cls(
            command=req_str(data, "command", where),
            timeout_s=opt_int(data, "timeout_s", 600, where),
        )


@dataclass(frozen=True)
class VerificationSpec:
    mode: str = "patch"
    copy_paths: list[str] = field(default_factory=list)
    verify_command: str = ""
    verdict_file: str = ""

    def __post_init__(self) -> None:
        if self.mode not in VERIFICATION_MODES:
            raise ContractError(f"verification.mode: expected one of {sorted(VERIFICATION_MODES)}")
        if self.mode == "artifact":
            if not self.verify_command:
                raise ContractError("verification.verify_command: required for artifact mode")
            if not self.verdict_file:
                raise ContractError("verification.verdict_file: required for artifact mode")
            if not self.copy_paths:
                raise ContractError("verification.copy_paths: required for artifact mode")

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "copy_paths": list(self.copy_paths),
            "verify_command": self.verify_command,
            "verdict_file": self.verdict_file,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "verification") -> "VerificationSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"mode", "copy_paths", "verify_command", "verdict_file"}, where)
        return cls(
            mode=opt_str(data, "mode", "patch", where),
            copy_paths=[str(p) for p in opt_list(data, "copy_paths", where)],
            verify_command=opt_str(data, "verify_command", "", where),
            verdict_file=opt_str(data, "verdict_file", "", where),
        )


@dataclass(frozen=True)
class TaskEnv:
    task_id: str
    task_fingerprint: str
    benchmark: str
    benchmark_version: str
    image: ImageSpec
    setup: list[SetupStep] = field(default_factory=list)
    workdir: str = "/workspace"
    seed: dict[str, str] = field(default_factory=dict)
    test_command: str = ""
    verification: VerificationSpec = field(default_factory=VerificationSpec)
    manage_git: bool = True

    def __post_init__(self) -> None:
        if not self.task_id:
            raise ContractError("task_env.task_id: must not be empty")
        if not is_hex64(self.task_fingerprint):
            raise ContractError("task_env.task_fingerprint: expected a sha256 hex digest")
        if not self.benchmark:
            raise ContractError("task_env.benchmark: must not be empty")
        if not self.benchmark_version:
            raise ContractError("task_env.benchmark_version: must not be empty")
        if not self.workdir:
            raise ContractError("task_env.workdir: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_fingerprint": self.task_fingerprint,
            "benchmark": self.benchmark,
            "benchmark_version": self.benchmark_version,
            "image": self.image.to_dict(),
            "setup": [s.to_dict() for s in self.setup],
            "workdir": self.workdir,
            "seed": dict(self.seed),
            "test_command": self.test_command,
            "verification": self.verification.to_dict(),
            "manage_git": self.manage_git,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "task_env") -> "TaskEnv":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data,
            {
                "task_id",
                "task_fingerprint",
                "benchmark",
                "benchmark_version",
                "image",
                "setup",
                "workdir",
                "seed",
                "test_command",
                "verification",
                "manage_git",
            },
            where,
        )
        seed = req_dict(data, "seed", where)
        return cls(
            task_id=req_str(data, "task_id", where),
            task_fingerprint=req_str(data, "task_fingerprint", where),
            benchmark=req_str(data, "benchmark", where),
            benchmark_version=req_str(data, "benchmark_version", where),
            image=ImageSpec.from_dict(req_dict(data, "image", where), f"{where}.image"),
            setup=[
                SetupStep.from_dict(item, f"{where}.setup[{i}]")
                for i, item in enumerate(opt_list(data, "setup", where))
            ],
            workdir=opt_str(data, "workdir", "/workspace", where),
            seed={str(k): str(v) for k, v in seed.items()},
            test_command=opt_str(data, "test_command", "", where),
            verification=VerificationSpec.from_dict(
                req_dict(data, "verification", where), f"{where}.verification"
            ),
            manage_git=opt_bool(data, "manage_git", True, where),
        )

    def digest(self) -> str:
        return hash_json(self.to_dict())


@dataclass(frozen=True)
class HarnessOverlay:
    manifest_id: str
    manifest_hash: str
    install: Install
    entrypoint: Entrypoint
    artifacts: Artifacts

    def __post_init__(self) -> None:
        require_prefix(self.manifest_id, "harn", "harness.manifest_id")
        if not is_hex64(self.manifest_hash):
            raise ContractError("harness.manifest_hash: expected a sha256 hex digest")

    def to_dict(self) -> dict[str, Any]:
        return {
            "manifest_id": self.manifest_id,
            "manifest_hash": self.manifest_hash,
            "install": self.install.to_dict(),
            "entrypoint": self.entrypoint.to_dict(),
            "artifacts": self.artifacts.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "harness") -> "HarnessOverlay":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data, {"manifest_id", "manifest_hash", "install", "entrypoint", "artifacts"}, where
        )
        return cls(
            manifest_id=req_str(data, "manifest_id", where),
            manifest_hash=req_str(data, "manifest_hash", where),
            install=Install.from_dict(req_dict(data, "install", where), f"{where}.install"),
            entrypoint=Entrypoint.from_dict(
                req_dict(data, "entrypoint", where), f"{where}.entrypoint"
            ),
            artifacts=Artifacts.from_dict(
                req_dict(data, "artifacts", where), f"{where}.artifacts"
            ),
        )

    @classmethod
    def from_manifest(cls, manifest: HarnessManifest) -> "HarnessOverlay":
        manifest.assert_frozen()
        return cls(
            manifest_id=manifest.manifest_id,
            manifest_hash=manifest.content_hash,
            install=manifest.install,
            entrypoint=manifest.entrypoint,
            artifacts=manifest.artifacts,
        )


@dataclass(frozen=True)
class NetworkPolicy:
    mode: str = "none"
    allow: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.mode not in NETWORK_MODES:
            raise ContractError(f"policy.network.mode: expected one of {sorted(NETWORK_MODES)}")
        if self.mode == "egress-allowlist" and not self.allow:
            raise ContractError("policy.network.allow: required for egress-allowlist")

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "allow": list(self.allow)}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "network") -> "NetworkPolicy":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"mode", "allow"}, where)
        return cls(
            mode=opt_str(data, "mode", "none", where),
            allow=[str(x) for x in opt_list(data, "allow", where)],
        )


@dataclass(frozen=True)
class Policy:
    network: NetworkPolicy = field(default_factory=NetworkPolicy)
    resources: Resources = field(default_factory=lambda: Resources(cpus=2, memory_mb=4096))
    timeout_s: int = 900

    def __post_init__(self) -> None:
        if self.timeout_s <= 0:
            raise ContractError("policy.timeout_s: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "network": self.network.to_dict(),
            "resources": self.resources.to_dict(),
            "timeout_s": self.timeout_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "policy") -> "Policy":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"network", "resources", "timeout_s"}, where)
        return cls(
            network=NetworkPolicy.from_dict(opt_dict(data, "network", where), f"{where}.network"),
            resources=Resources.from_dict(opt_dict(data, "resources", where), f"{where}.resources"),
            timeout_s=opt_int(data, "timeout_s", 900, where),
        )


@dataclass(frozen=True)
class EnvironmentRecipe:
    recipe_id: str
    spec_digest: str
    env_digest: str
    task_env: TaskEnv
    harness: HarnessOverlay
    policy: Policy
    resolved_image_digest: str = ""
    parent_recipe_id: Optional[str] = None
    repair_reason: Optional[str] = None
    created_at: float = field(default_factory=time.time)
    created_by: str = "onboarding-agent"
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"recipe: unsupported schema_version {self.schema_version}")
        expected_spec = compute_spec_digest(self.task_env, self.harness, self.policy)
        if self.spec_digest and self.spec_digest != expected_spec:
            raise ContractError("recipe.spec_digest: does not match the recipe content")
        if not self.spec_digest:
            object.__setattr__(self, "spec_digest", expected_spec)
        expected_id = f"rec_{expected_spec[:12]}"
        if self.recipe_id and self.recipe_id != expected_id:
            raise ContractError(f"recipe.recipe_id: expected {expected_id!r}")
        if not self.recipe_id:
            object.__setattr__(self, "recipe_id", expected_id)
        if self.resolved_image_digest:
            object.__setattr__(
                self, "resolved_image_digest", normalize_digest(self.resolved_image_digest)
            )
        expected_env = compute_env_digest(expected_spec, self.resolved_image_digest)
        if self.env_digest and self.env_digest != expected_env:
            raise ContractError("recipe.env_digest: does not match spec + resolved image")
        if not self.env_digest:
            object.__setattr__(self, "env_digest", expected_env)
        if self.parent_recipe_id is not None:
            require_prefix(self.parent_recipe_id, "rec", "recipe.parent_recipe_id")

    @classmethod
    def compose(
        cls,
        task_env: TaskEnv,
        manifest: HarnessManifest,
        policy: Policy,
        *,
        created_by: str = "onboarding-agent",
    ) -> "EnvironmentRecipe":
        overlay = HarnessOverlay.from_manifest(manifest)
        spec = compute_spec_digest(task_env, overlay, policy)
        return cls(
            recipe_id=f"rec_{spec[:12]}",
            spec_digest=spec,
            env_digest=compute_env_digest(spec, ""),
            task_env=task_env,
            harness=overlay,
            policy=policy,
            created_by=created_by,
        )

    def with_resolved_image(self, image_digest: str) -> "EnvironmentRecipe":
        digest = normalize_digest(image_digest)
        return replace(
            self,
            resolved_image_digest=digest,
            env_digest=compute_env_digest(self.spec_digest, digest),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "recipe_id": self.recipe_id,
            "spec_digest": self.spec_digest,
            "env_digest": self.env_digest,
            "resolved_image_digest": self.resolved_image_digest,
            "task_env": self.task_env.to_dict(),
            "harness": self.harness.to_dict(),
            "policy": self.policy.to_dict(),
            "parent_recipe_id": self.parent_recipe_id,
            "repair_reason": self.repair_reason,
            "created_at": self.created_at,
            "created_by": self.created_by,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "recipe") -> "EnvironmentRecipe":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "recipe_id",
                "spec_digest",
                "env_digest",
                "resolved_image_digest",
                "task_env",
                "harness",
                "policy",
                "parent_recipe_id",
                "repair_reason",
                "created_at",
                "created_by",
            },
            where,
        )
        return cls(
            recipe_id=req_str(data, "recipe_id", where),
            spec_digest=req_str(data, "spec_digest", where),
            env_digest=req_str(data, "env_digest", where),
            task_env=TaskEnv.from_dict(req_dict(data, "task_env", where), f"{where}.task_env"),
            harness=HarnessOverlay.from_dict(
                req_dict(data, "harness", where), f"{where}.harness"
            ),
            policy=Policy.from_dict(req_dict(data, "policy", where), f"{where}.policy"),
            resolved_image_digest=opt_str(data, "resolved_image_digest", "", where),
            parent_recipe_id=(data.get("parent_recipe_id") or None),
            repair_reason=(data.get("repair_reason") or None),
            created_at=opt_number(data, "created_at", time.time(), where),
            created_by=opt_str(data, "created_by", "onboarding-agent", where),
        )


def compute_spec_digest(task_env: TaskEnv, harness: HarnessOverlay, policy: Policy) -> str:
    return hash_json(
        {
            "task_env": task_env.to_dict(),
            "harness": harness.to_dict(),
            "policy": policy.to_dict(),
        }
    )


def compute_env_digest(spec_digest: str, resolved_image_digest: str) -> str:
    return hash_json(
        {
            "spec_digest": spec_digest,
            "resolved_image_digest": resolved_image_digest,
        }
    )
