"""Terminal-Bench 2.x / Harbor task loader.

Supports the **separate verifier** layout used by current Terminal-Bench tasks:

    task_dir/
      task.toml              # artifacts, [task], [verifier], [environment], ...
      instruction.md
      environment/Dockerfile # agent environment (build context: environment/)
      tests/Dockerfile       # verifier environment (build context: tests/)
      tests/test.sh          # writes /logs/verifier/reward.txt
      solution/solve.sh      # oracle solution (gold; never shipped to the agent)

The resulting Task uses artifact verification (see
`evalops.orchestrator.artifact_verify`). Shared-verifier tasks (no
tests/Dockerfile) are deliberately rejected rather than silently run in a
weaker isolation mode.
"""

from __future__ import annotations

import base64
import re
import tomllib
from pathlib import Path
from typing import Any

from evalops.core.hashing import hash_tree, sha256_text
from evalops.core.models import Task

_WORKDIR_RE = re.compile(r"^\s*WORKDIR\s+(.+?)\s*$", re.IGNORECASE)


def _parse_workdir(dockerfile: Path, default: str = "/app") -> str:
    if not dockerfile.exists():
        return default
    workdir = default
    for line in dockerfile.read_text(encoding="utf-8", errors="replace").splitlines():
        match = _WORKDIR_RE.match(line)
        if match:
            workdir = match.group(1).strip().strip('"').strip("'")
    return workdir


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _declared_license(data: dict[str, Any]) -> tuple[str, str]:
    """Return ``(license, field)`` declared by a Terminal-Bench task.

    Upstream task metadata is not perfectly uniform: some suites put the
    license under ``[metadata]``, some under ``[task]``, and a few use a
    top-level key. Read all three without inventing a value. An undeclared
    license stays explicit (``""``) so registration can record ``unknown``
    rather than silently inheriting a permissive default.
    """
    metadata = data.get("metadata") or {}
    task_meta = data.get("task") or {}
    for field, value in (
        ("metadata.license", metadata.get("license")),
        ("task.license", task_meta.get("license")),
        ("license", data.get("license")),
    ):
        if isinstance(value, str) and value.strip():
            return value.strip(), field
    return "", ""


def _load_solution(task_dir: Path) -> dict[str, Any]:
    solution_dir = task_dir / "solution"
    if not solution_dir.exists():
        return {"gold_files": {}, "gold_command": ""}
    files: dict[str, Any] = {}
    for file in sorted(solution_dir.rglob("*")):
        if not file.is_file():
            continue
        try:
            content: Any = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            # Gold fixtures are not always text: layout tasks ship reference
            # PNGs that solve.py opens directly. Dropping them makes an
            # otherwise valid oracle fail with FileNotFoundError. Keep the
            # bytes in the secret store with an explicit encoding marker so
            # health can materialise them exactly.
            content = {
                "encoding": "base64",
                "data": base64.b64encode(file.read_bytes()).decode("ascii"),
            }
        rel = file.relative_to(solution_dir).as_posix()
        # CRITICAL: gold must live OUTSIDE the task's workspace/artifact tree.
        # Terminal-Bench tasks often declare the whole workdir (e.g. "/app/") as
        # an artifact; anything we place inside it is copied into the verifier
        # and can trip the verifier's own structural gates. `/solution` matches
        # Harbor's own mount convention (some solve.sh scripts hardcode it).
        files[f"/solution/{rel}"] = content
    command = "bash /solution/solve.sh" if (solution_dir / "solve.sh").exists() else ""
    return {"gold_files": files, "gold_command": command}


def _normalize_artifact_specs(raw: list[Any]) -> list[dict[str, Any]]:
    """Normalise Harbor artifact declarations to one explicit shape.

    Terminal-Bench allows either a path string or a mapping such as
    ``{source = "...", exclude = [...]}``. A mapping with ``service`` names an
    artifact collected from an auxiliary compose service; that requires the
    multi-container runtime and is surfaced as unsupported rather than turned
    into the string ``"{'source': ...}"`` and copied out of the agent.
    """
    specs: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            specs.append({"source": item, "exclude": []})
        elif isinstance(item, dict) and isinstance(item.get("source"), str):
            spec = dict(item)
            spec["exclude"] = list(item.get("exclude") or [])
            specs.append(spec)
        else:
            raise ValueError(f"unsupported artifact declaration: {item!r}")
    return specs


def load_terminal_bench(task_dir: str | Path) -> tuple[Task, dict[str, Any]]:
    """Load a Terminal-Bench task directory.

    Returns (task, gold) where gold is `{"gold_files": ..., "gold_command": ...}`
    suitable for `SecretStore.put_gold_script`.
    """
    directory = Path(task_dir).resolve()
    toml_path = directory / "task.toml"
    if not toml_path.exists():
        raise FileNotFoundError(f"not a Terminal-Bench task (no task.toml): {directory}")

    data = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    task_meta = data.get("task", {})
    verifier_meta = data.get("verifier", {})
    env_meta = data.get("environment", {})

    env_dir = directory / "environment"
    tests_dir = directory / "tests"
    if not (env_dir / "Dockerfile").exists():
        raise FileNotFoundError(f"missing environment/Dockerfile in {directory}")
    if not (tests_dir / "Dockerfile").exists():
        raise NotImplementedError(
            f"{directory.name}: shared-verifier Terminal-Bench tasks are not supported. "
            f"Convert to separate-verifier mode (tests/Dockerfile) — see the upstream "
            f"SEPARATE_VERIFIER_CONVERSION.md."
        )

    instruction_path = directory / "instruction.md"
    if not instruction_path.exists():
        raise FileNotFoundError(f"missing instruction.md in {directory}")
    instruction = _read_text(instruction_path)

    version = str(task_meta.get("version", "unknown"))
    task_id = directory.name
    workdir = _parse_workdir(env_dir / "Dockerfile")

    # Content-addressed image tags: a task's image is built once per content
    # version, not once per trial (design doc §5 economics).
    agent_tag = "evalops-tb-" + sha256_text(
        f"{task_id}:{version}:{hash_tree(env_dir)}"
    )[:16]
    verifier_tag = "evalops-tb-verify-" + sha256_text(
        f"{task_id}:{version}:{hash_tree(tests_dir)}"
    )[:16]

    copy_paths = list(data.get("artifacts") or [f"{workdir.rstrip('/')}/"])
    artifact_specs = _normalize_artifact_specs(copy_paths)
    unsupported = [
        f"multi-container artifact service={spec['service']!r} ({spec['source']})"
        for spec in artifact_specs
        if spec.get("service")
    ]
    verifier_timeout = int(verifier_meta.get("timeout_sec", 900))
    resources = {
        "cpus": env_meta.get("cpus"),
        "memory_mb": env_meta.get("memory_mb"),
    }
    resources = {k: v for k, v in resources.items() if v is not None}

    verification = {
        "mode": "artifact",
        "copy_paths": copy_paths,
        "artifact_specs": artifact_specs,
        "verify_command": "bash /tests/test.sh",
        "verdict_file": "/logs/verifier/reward.txt",
        "timeout_seconds": verifier_timeout,
        "agent": {
            "build_context": str(env_dir),
            "dockerfile": str(env_dir / "Dockerfile"),
            "image_tag": agent_tag,
            "resources": resources,
        },
        "verifier": {
            "build_context": str(tests_dir),
            "dockerfile": str(tests_dir / "Dockerfile"),
            "image_tag": verifier_tag,
            "workdir": workdir,
            "network": False,
            "timeout_seconds": verifier_timeout,
            "resources": resources,
        },
    }

    license_name, license_field = _declared_license(data)
    metadata = {
        "source": "terminal-bench",
        "task_dir": str(directory),
        "license": license_name,
        "license_field": license_field,
        "category": data.get("metadata", {}).get("category"),
        "subcategory": data.get("metadata", {}).get("subcategory"),
        "tags": list(data.get("metadata", {}).get("tags", []) or []),
        "author": data.get("metadata", {}).get("author_name"),
        "expert_time_estimate_hours": data.get("metadata", {}).get("expert_time_estimate_hours"),
        "environment_mode": verifier_meta.get("environment_mode", "unknown"),
        "schema_version": data.get("schema_version"),
    }
    if unsupported:
        # Only unsupported tasks carry this key, so supported task
        # fingerprints/provenance do not change for an empty list.
        metadata["unsupported_features"] = unsupported

    task = Task(
        task_id=task_id,
        benchmark="terminal-bench",
        version=version,
        instruction=instruction,
        base_image="(built)",
        setup=[],
        test_command="",
        workdir=workdir,
        files={},
        network=bool(env_meta.get("network", True)),
        timeout_seconds=int(data.get("agent", {}).get("timeout_sec", 900)),
        metadata=metadata,
        verification=verification,
    )
    return task, _load_solution(directory)
