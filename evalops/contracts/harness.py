"""HarnessManifest: the declarative harness contract.

The onboarding agent produces this; the planner and trial executor consume it.
Only a frozen manifest may appear in a RunSpec.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, Optional

from evalops.contracts.base import (
    ContractError,
    as_enum,
    check_schema,
    content_id,
    is_hex40,
    is_hex64,
    opt_bool,
    opt_dict,
    opt_int,
    opt_list,
    opt_number,
    opt_str,
    reject_unknown,
    req_bool,
    req_dict,
    req_int,
    req_list,
    req_str,
    require_prefix,
)
from evalops.contracts.enums import ManifestStatus, ResumeMode
from evalops.core.hashing import hash_json


INSTALL_KINDS = frozenset({"pip", "npm", "binary", "script", "none"})
ARTIFACT_MODES = frozenset({"diff", "copy"})
HEADLESS_STDIN = frozenset({"closed", "empty"})
CHECK_STATUSES = frozenset({"pass", "fail", "skip"})
GATE_VERDICTS = frozenset({"pass", "fail"})

REQUIRED_GATE_CHECKS = frozenset(
    {
        "clone",
        "install",
        "build_reproducible",
        "headless_boot",
        "one_task",
        "gateway_transcript",
        "clean_exit",
        "no_task_mutation",
        "resources_declared",
    }
)


@dataclass(frozen=True)
class Source:
    repo_url: str
    commit: str
    subdir: str = "."
    license: str = ""

    def __post_init__(self) -> None:
        if not self.repo_url:
            raise ContractError("source.repo_url: must not be empty")
        if not is_hex40(self.commit):
            raise ContractError("source.commit: expected a resolved 40-hex commit SHA")
        if not self.subdir:
            raise ContractError("source.subdir: must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "repo_url": self.repo_url,
            "commit": self.commit,
            "subdir": self.subdir,
            "license": self.license,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "source") -> "Source":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"repo_url", "commit", "subdir", "license"}, where)
        return cls(
            repo_url=req_str(data, "repo_url", where),
            commit=req_str(data, "commit", where),
            subdir=opt_str(data, "subdir", ".", where),
            license=opt_str(data, "license", "", where),
        )


@dataclass(frozen=True)
class Install:
    kind: str
    command: str
    workdir: str
    timeout_s: int = 900
    cache_key: str = ""

    def __post_init__(self) -> None:
        if self.kind not in INSTALL_KINDS:
            raise ContractError(f"install.kind: expected one of {sorted(INSTALL_KINDS)}")
        if self.kind != "none" and not self.command:
            raise ContractError("install.command: required unless kind is 'none'")
        if self.timeout_s <= 0:
            raise ContractError("install.timeout_s: must be positive")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "command": self.command,
            "workdir": self.workdir,
            "timeout_s": self.timeout_s,
            "cache_key": self.cache_key,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "install") -> "Install":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"kind", "command", "workdir", "timeout_s", "cache_key"}, where)
        return cls(
            kind=req_str(data, "kind", where),
            command=opt_str(data, "command", "", where),
            workdir=opt_str(data, "workdir", "/workspace", where),
            timeout_s=opt_int(data, "timeout_s", 900, where),
            cache_key=opt_str(data, "cache_key", "", where),
        )


@dataclass(frozen=True)
class Entrypoint:
    command_template: str
    workdir: str = "/workspace"
    shell: bool = True
    env: dict[str, str] = field(default_factory=dict)
    timeout_s: int = 900

    def __post_init__(self) -> None:
        if not self.command_template:
            raise ContractError("entrypoint.command_template: must not be empty")
        if self.timeout_s <= 0:
            raise ContractError("entrypoint.timeout_s: must be positive")
        for key, value in self.env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ContractError("entrypoint.env: keys and values must be strings")

    def to_dict(self) -> dict[str, Any]:
        return {
            "command_template": self.command_template,
            "workdir": self.workdir,
            "shell": self.shell,
            "env": dict(self.env),
            "timeout_s": self.timeout_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "entrypoint") -> "Entrypoint":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"command_template", "workdir", "shell", "env", "timeout_s"}, where)
        env = req_dict(data, "env", where)
        for key, value in env.items():
            if not isinstance(key, str) or not isinstance(value, str):
                raise ContractError(f"{where}.env: keys and values must be strings")
        return cls(
            command_template=req_str(data, "command_template", where),
            workdir=opt_str(data, "workdir", "/workspace", where),
            shell=opt_bool(data, "shell", True, where),
            env=dict(env),
            timeout_s=opt_int(data, "timeout_s", 900, where),
        )


@dataclass(frozen=True)
class ModelContract:
    api: str
    base_url_env: str
    api_key_env: str
    model_env: str
    extra_headers: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.api:
            raise ContractError("model_contract.api: must not be empty")
        for name in (self.base_url_env, self.api_key_env, self.model_env):
            if not name:
                raise ContractError("model_contract: env names must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "api": self.api,
            "base_url_env": self.base_url_env,
            "api_key_env": self.api_key_env,
            "model_env": self.model_env,
            "extra_headers": dict(self.extra_headers),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "model_contract") -> "ModelContract":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data, {"api", "base_url_env", "api_key_env", "model_env", "extra_headers"}, where
        )
        return cls(
            api=req_str(data, "api", where),
            base_url_env=req_str(data, "base_url_env", where),
            api_key_env=req_str(data, "api_key_env", where),
            model_env=req_str(data, "model_env", where),
            extra_headers=dict(opt_dict(data, "extra_headers", where)),
        )


@dataclass(frozen=True)
class Headless:
    stdin: str = "closed"
    tty: bool = False
    non_interactive_flags: list[str] = field(default_factory=list)
    exit_after_run: bool = True

    def __post_init__(self) -> None:
        if self.stdin not in HEADLESS_STDIN:
            raise ContractError(f"headless.stdin: expected one of {sorted(HEADLESS_STDIN)}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "stdin": self.stdin,
            "tty": self.tty,
            "non_interactive_flags": list(self.non_interactive_flags),
            "exit_after_run": self.exit_after_run,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "headless") -> "Headless":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"stdin", "tty", "non_interactive_flags", "exit_after_run"}, where)
        return cls(
            stdin=opt_str(data, "stdin", "closed", where),
            tty=opt_bool(data, "tty", False, where),
            non_interactive_flags=[str(x) for x in opt_list(data, "non_interactive_flags", where)],
            exit_after_run=opt_bool(data, "exit_after_run", True, where),
        )


@dataclass(frozen=True)
class ArtifactSpec:
    path: str
    required: bool = True
    mode: str = "diff"

    def __post_init__(self) -> None:
        if not self.path:
            raise ContractError("artifacts.collect[].path: must not be empty")
        if self.mode not in ARTIFACT_MODES:
            raise ContractError(f"artifacts.collect[].mode: expected one of {sorted(ARTIFACT_MODES)}")

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "required": self.required, "mode": self.mode}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "artifacts.collect[]") -> "ArtifactSpec":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"path", "required", "mode"}, where)
        return cls(
            path=req_str(data, "path", where),
            required=opt_bool(data, "required", True, where),
            mode=opt_str(data, "mode", "diff", where),
        )


@dataclass(frozen=True)
class Artifacts:
    collect: list[ArtifactSpec] = field(default_factory=list)
    max_bytes: int = 536870912

    def __post_init__(self) -> None:
        if self.max_bytes < 0:
            raise ContractError("artifacts.max_bytes: must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {"collect": [a.to_dict() for a in self.collect], "max_bytes": self.max_bytes}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "artifacts") -> "Artifacts":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"collect", "max_bytes"}, where)
        return cls(
            collect=[
                ArtifactSpec.from_dict(item, f"{where}.collect[{i}]")
                for i, item in enumerate(req_list(data, "collect", where))
            ],
            max_bytes=opt_int(data, "max_bytes", 536870912, where),
        )


@dataclass(frozen=True)
class CapabilityBudget:
    """The harness's own workflow floor and the budget applied on top of it.

    ``floor_source`` names where the floor came from. ``"unknown"`` means no
    sourced floor exists, so a run under this manifest can never be classified
    as a setup-budget defect.
    """

    floor_steps: int = 0
    floor_source: str = "unknown"
    multiplier: float = 2.0
    applied_steps: int = 0
    floor_timeout_s: int = 0
    applied_timeout_s: int = 0

    def __post_init__(self) -> None:
        if self.floor_steps < 0 or self.applied_steps < 0:
            raise ContractError("capabilities.budget: step limits must be non-negative")
        if self.floor_timeout_s < 0 or self.applied_timeout_s < 0:
            raise ContractError("capabilities.budget: timeouts must be non-negative")
        if not str(self.floor_source).strip():
            raise ContractError("capabilities.budget.floor_source must name its source")
        if self.multiplier <= 0:
            raise ContractError("capabilities.budget.multiplier must be positive")
        object.__setattr__(self, "multiplier", float(self.multiplier))
        object.__setattr__(self, "floor_source", str(self.floor_source))

    def to_dict(self) -> dict[str, Any]:
        return {
            "floor_steps": self.floor_steps,
            "floor_source": self.floor_source,
            "multiplier": self.multiplier,
            "applied_steps": self.applied_steps,
            "floor_timeout_s": self.floor_timeout_s,
            "applied_timeout_s": self.applied_timeout_s,
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], where: str = "capabilities.budget"
    ) -> "CapabilityBudget":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, set(cls.__dataclass_fields__), where)
        return cls(
            floor_steps=opt_int(data, "floor_steps", 0, where),
            floor_source=opt_str(data, "floor_source", "unknown", where),
            multiplier=opt_number(data, "multiplier", 2.0, where),
            applied_steps=opt_int(data, "applied_steps", 0, where),
            floor_timeout_s=opt_int(data, "floor_timeout_s", 0, where),
            applied_timeout_s=opt_int(data, "applied_timeout_s", 0, where),
        )


@dataclass(frozen=True)
class Capabilities:
    resume: ResumeMode = ResumeMode.NONE
    network: bool = True
    max_steps: int = 60
    timeout_s: int = 900
    multi_container: bool = False
    gpu: bool = False
    # temperature and the tool allowlist change what the harness can do exactly
    # like the step limit does, so they are frozen into the manifest: two runs
    # under different settings are different measurements, never a delta.
    temperature: float = 0.0
    tool_allowlist: list[str] = field(default_factory=list)
    # The floor is the harness's own workflow; the applied limit is what the
    # scan froze. An unknown floor stays out of the comparability key so a
    # manifest predating the floor keeps its key.
    budget: CapabilityBudget = field(default_factory=CapabilityBudget)

    def __post_init__(self) -> None:
        if self.max_steps < 0:
            raise ContractError("capabilities.max_steps: must be non-negative")
        if self.timeout_s <= 0:
            raise ContractError("capabilities.timeout_s: must be positive")
        # Normalize so int 0 and float 0.0 hash identically after a round trip.
        object.__setattr__(self, "temperature", float(self.temperature))
        if not 0.0 <= self.temperature <= 2.0:
            raise ContractError("capabilities.temperature: must be between 0 and 2")
        object.__setattr__(
            self, "tool_allowlist", [str(tool) for tool in self.tool_allowlist]
        )
        if any(not tool.strip() for tool in self.tool_allowlist):
            raise ContractError("capabilities.tool_allowlist: tool names must not be empty")

    def to_dict(self) -> dict[str, Any]:
        data = {
            "resume": self.resume.value,
            "network": self.network,
            "max_steps": self.max_steps,
            "timeout_s": self.timeout_s,
            "multi_container": self.multi_container,
            "gpu": self.gpu,
            "temperature": self.temperature,
            "tool_allowlist": list(self.tool_allowlist),
        }
        # An unknown floor is not a recorded capability: leaving it out keeps a
        # manifest that predates the floor on its existing comparability key.
        if self.budget.floor_steps > 0 or self.budget.floor_source != "unknown":
            data["budget"] = self.budget.to_dict()
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "capabilities") -> "Capabilities":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(
            data,
            {
                "resume",
                "network",
                "max_steps",
                "timeout_s",
                "multi_container",
                "gpu",
                "temperature",
                "tool_allowlist",
                "budget",
            },
            where,
        )
        from evalops.contracts.base import opt_number

        raw_budget = data.get("budget")
        return cls(
            resume=as_enum(ResumeMode, data.get("resume", ResumeMode.NONE.value), f"{where}.resume"),
            network=opt_bool(data, "network", True, where),
            max_steps=opt_int(data, "max_steps", 60, where),
            timeout_s=opt_int(data, "timeout_s", 900, where),
            multi_container=opt_bool(data, "multi_container", False, where),
            gpu=opt_bool(data, "gpu", False, where),
            temperature=opt_number(data, "temperature", 0.0, where),
            tool_allowlist=[str(tool) for tool in opt_list(data, "tool_allowlist", where)],
            budget=(
                CapabilityBudget.from_dict(raw_budget, f"{where}.budget")
                if isinstance(raw_budget, Mapping)
                else CapabilityBudget()
            ),
        )


@dataclass(frozen=True)
class Resources:
    cpus: float
    memory_mb: int
    disk_mb: int = 10240
    gpus: int = 0

    def __post_init__(self) -> None:
        # Normalize to float so int 2 and float 2.0 produce the same canonical
        # JSON (and therefore the same content hash) after a round trip.
        object.__setattr__(self, "cpus", float(self.cpus))
        if self.cpus <= 0:
            raise ContractError("resources.cpus: must be positive")
        if self.memory_mb <= 0:
            raise ContractError("resources.memory_mb: must be positive")
        if self.disk_mb < 0:
            raise ContractError("resources.disk_mb: must be non-negative")
        if self.gpus < 0:
            raise ContractError("resources.gpus: must be non-negative")

    def to_dict(self) -> dict[str, Any]:
        return {
            "cpus": self.cpus,
            "memory_mb": self.memory_mb,
            "disk_mb": self.disk_mb,
            "gpus": self.gpus,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "resources") -> "Resources":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"cpus", "memory_mb", "disk_mb", "gpus"}, where)
        from evalops.contracts.base import req_number

        return cls(
            cpus=req_number(data, "cpus", where),
            memory_mb=req_int(data, "memory_mb", where),
            disk_mb=opt_int(data, "disk_mb", 10240, where),
            gpus=opt_int(data, "gpus", 0, where),
        )


@dataclass(frozen=True)
class Health:
    version_command: str = ""
    smoke_command: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"version_command": self.version_command, "smoke_command": self.smoke_command}

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "health") -> "Health":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"version_command", "smoke_command"}, where)
        return cls(
            version_command=opt_str(data, "version_command", "", where),
            smoke_command=opt_str(data, "smoke_command", "", where),
        )


@dataclass(frozen=True)
class GateCheck:
    id: str
    required: bool
    status: str
    detail: str = ""
    evidence: str = ""
    duration_s: float = 0.0

    def __post_init__(self) -> None:
        if not self.id:
            raise ContractError("gate check id: must not be empty")
        if self.status not in CHECK_STATUSES:
            raise ContractError(f"gate check {self.id!r}: status must be one of {sorted(CHECK_STATUSES)}")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "required": self.required,
            "status": self.status,
            "detail": self.detail,
            "evidence": self.evidence,
            "duration_s": self.duration_s,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "gate_check") -> "GateCheck":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        reject_unknown(data, {"id", "required", "status", "detail", "evidence", "duration_s"}, where)
        from evalops.contracts.base import opt_number

        return cls(
            id=req_str(data, "id", where),
            required=req_bool(data, "required", where),
            status=req_str(data, "status", where),
            detail=opt_str(data, "detail", "", where),
            evidence=opt_str(data, "evidence", "", where),
            duration_s=opt_number(data, "duration_s", 0.0, where),
        )


@dataclass(frozen=True)
class HarnessGateReport:
    manifest_id: str
    checks: list[GateCheck]
    verdict: str
    created_at: float = field(default_factory=time.time)
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"gate report: unsupported schema_version {self.schema_version}")
        if self.verdict not in GATE_VERDICTS:
            raise ContractError(f"gate report: verdict must be one of {sorted(GATE_VERDICTS)}")
        if not self.checks:
            raise ContractError("gate report: checks must not be empty")
        ids = [check.id for check in self.checks]
        if len(ids) != len(set(ids)):
            raise ContractError("gate report: duplicate check ids")
        by_id = {check.id: check for check in self.checks}
        missing = REQUIRED_GATE_CHECKS - set(by_id)
        if missing:
            raise ContractError(f"gate report: missing required checks: {sorted(missing)}")
        for check_id in REQUIRED_GATE_CHECKS:
            if not by_id[check_id].required:
                raise ContractError(f"gate report: {check_id!r} must be a required check")

    @property
    def passed(self) -> bool:
        return self.verdict == "pass" and all(
            check.status == "pass" for check in self.checks if check.required
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_id": self.manifest_id,
            "checks": [c.to_dict() for c in self.checks],
            "verdict": self.verdict,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "gate_report") -> "HarnessGateReport":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(data, {"schema_version", "manifest_id", "checks", "verdict", "created_at"}, where)
        from evalops.contracts.base import opt_number

        return cls(
            manifest_id=req_str(data, "manifest_id", where),
            checks=[
                GateCheck.from_dict(item, f"{where}.checks[{i}]")
                for i, item in enumerate(req_list(data, "checks", where))
            ],
            verdict=req_str(data, "verdict", where),
            created_at=opt_number(data, "created_at", time.time(), where),
        )


@dataclass(frozen=True)
class HarnessManifest:
    name: str
    version: str
    source: Source
    install: Install
    entrypoint: Entrypoint
    model_contract: ModelContract
    headless: Headless = field(default_factory=Headless)
    artifacts: Artifacts = field(default_factory=Artifacts)
    capabilities: Capabilities = field(default_factory=Capabilities)
    resources: Resources = field(default_factory=lambda: Resources(cpus=2, memory_mb=4096))
    health: Health = field(default_factory=Health)
    metadata: dict[str, Any] = field(default_factory=dict)
    manifest_id: str = ""
    content_hash: str = ""
    status: ManifestStatus = ManifestStatus.DRAFT
    created_at: float = field(default_factory=time.time)
    frozen_at: Optional[float] = None
    schema_version: int = 1

    def __post_init__(self) -> None:
        if self.schema_version != 1:
            raise ContractError(f"manifest: unsupported schema_version {self.schema_version}")
        if not self.name:
            raise ContractError("manifest.name: must not be empty")
        if not self.version:
            raise ContractError("manifest.version: must not be empty")
        if not self.manifest_id:
            object.__setattr__(self, "manifest_id", content_id("harn", self.identity_payload()))
        if self.status == ManifestStatus.FROZEN:
            require_prefix(self.manifest_id, "harn", "manifest.manifest_id")
            if not is_hex64(self.content_hash):
                raise ContractError("manifest.content_hash: frozen manifest needs a sha256")
            expected = hash_json(self.identity_payload())
            if expected != self.content_hash:
                raise ContractError("manifest.content_hash: does not match the manifest content")
            expected_id = f"harn_{expected[:12]}"
            if self.manifest_id != expected_id:
                raise ContractError(
                    f"manifest.manifest_id: frozen id must be {expected_id!r}, got {self.manifest_id!r}"
                )

    def identity_payload(self) -> dict[str, Any]:
        """The semantic content of the manifest; identity and timestamps excluded."""
        return {
            "schema_version": self.schema_version,
            "name": self.name,
            "version": self.version,
            "source": self.source.to_dict(),
            "install": self.install.to_dict(),
            "entrypoint": self.entrypoint.to_dict(),
            "model_contract": self.model_contract.to_dict(),
            "headless": self.headless.to_dict(),
            "artifacts": self.artifacts.to_dict(),
            "capabilities": self.capabilities.to_dict(),
            "resources": self.resources.to_dict(),
            "health": self.health.to_dict(),
            "metadata": dict(self.metadata),
        }

    def freeze(
        self,
        gate_report: HarnessGateReport,
        *,
        frozen_at: Optional[float] = None,
    ) -> "HarnessManifest":
        if self.status == ManifestStatus.FROZEN:
            raise ContractError("manifest is already frozen; create a new manifest for a change")
        if gate_report.manifest_id and gate_report.manifest_id != self.manifest_id:
            raise ContractError("manifest cannot be frozen: gate report belongs to another manifest")
        if not gate_report.passed:
            raise ContractError("manifest cannot be frozen: required gates did not pass")
        content = hash_json(self.identity_payload())
        return replace(
            self,
            manifest_id=f"harn_{content[:12]}",
            content_hash=content,
            status=ManifestStatus.FROZEN,
            frozen_at=time.time() if frozen_at is None else frozen_at,
        )

    def assert_frozen(self) -> "HarnessManifest":
        if self.status != ManifestStatus.FROZEN:
            raise ContractError(f"manifest {self.manifest_id!r} is not frozen")
        if not self.content_hash:
            raise ContractError(f"manifest {self.manifest_id!r} has no content hash")
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "manifest_id": self.manifest_id,
            "content_hash": self.content_hash,
            "status": self.status.value,
            "name": self.name,
            "version": self.version,
            "source": self.source.to_dict(),
            "install": self.install.to_dict(),
            "entrypoint": self.entrypoint.to_dict(),
            "model_contract": self.model_contract.to_dict(),
            "headless": self.headless.to_dict(),
            "artifacts": self.artifacts.to_dict(),
            "capabilities": self.capabilities.to_dict(),
            "resources": self.resources.to_dict(),
            "health": self.health.to_dict(),
            "metadata": dict(self.metadata),
            "created_at": self.created_at,
            "frozen_at": self.frozen_at,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any], where: str = "manifest") -> "HarnessManifest":
        if not isinstance(data, Mapping):
            raise ContractError(f"{where}: expected object")
        check_schema(data, where)
        reject_unknown(
            data,
            {
                "schema_version",
                "manifest_id",
                "content_hash",
                "status",
                "name",
                "version",
                "source",
                "install",
                "entrypoint",
                "model_contract",
                "headless",
                "artifacts",
                "capabilities",
                "resources",
                "health",
                "metadata",
                "created_at",
                "frozen_at",
            },
            where,
        )
        from evalops.contracts.base import opt_number

        return cls(
            name=req_str(data, "name", where),
            version=req_str(data, "version", where),
            source=Source.from_dict(req_dict(data, "source", where), f"{where}.source"),
            install=Install.from_dict(req_dict(data, "install", where), f"{where}.install"),
            entrypoint=Entrypoint.from_dict(
                req_dict(data, "entrypoint", where), f"{where}.entrypoint"
            ),
            model_contract=ModelContract.from_dict(
                req_dict(data, "model_contract", where), f"{where}.model_contract"
            ),
            headless=Headless.from_dict(opt_dict(data, "headless", where), f"{where}.headless"),
            artifacts=Artifacts.from_dict(opt_dict(data, "artifacts", where), f"{where}.artifacts"),
            capabilities=Capabilities.from_dict(
                opt_dict(data, "capabilities", where), f"{where}.capabilities"
            ),
            resources=Resources.from_dict(
                opt_dict(data, "resources", where), f"{where}.resources"
            ),
            health=Health.from_dict(opt_dict(data, "health", where), f"{where}.health"),
            metadata=opt_dict(data, "metadata", where),
            manifest_id=opt_str(data, "manifest_id", "", where),
            content_hash=opt_str(data, "content_hash", "", where),
            status=as_enum(ManifestStatus, data.get("status", ManifestStatus.DRAFT.value), f"{where}.status"),
            created_at=opt_number(data, "created_at", time.time(), where),
            frozen_at=(
                None
                if data.get("frozen_at") is None
                else float(data["frozen_at"])
            ),
        )
