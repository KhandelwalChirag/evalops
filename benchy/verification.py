"""Isolated verification with repeats and denominator integrity.

The verifier never runs in the agent's workspace. It receives a fresh group, the
declared artifacts/patch, and gold verifier material that is restored after the
patch is applied. Repeats run on the same artifacts; disagreement is an
exclusion (`VERIFIER_UNSTABLE`), never a model failure.
"""

from __future__ import annotations

import base64
import fnmatch
import json
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from benchy.config import Settings
from benchy.domain import TaskDef
from benchy.execution.base import LocalGroup, safe_relative
from benchy.execution.factory import GroupManager
from benchy.hashing import hash_tree, now, sha256_text
from benchy.states import FailureClass, Verdict
from benchy.store import Store

# SHA-256 of the empty input. An "environment" that hashes to this is not
# evidence of a reproducible environment; health must reject it explicitly.
EMPTY_TREE_HASH = sha256_text("")


# ---------------------------------------------------------------------------
# Terminal-Bench / Harbor image builds
# ---------------------------------------------------------------------------


def _docker(*args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def docker_image_exists(tag: str) -> bool:
    if not tag:
        return False
    try:
        return _docker("image", "inspect", tag, timeout=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def image_identity(tag: str) -> str:
    """Content identity of a built image (not just its mutable tag)."""
    from benchy.execution.factory import docker_available

    if not docker_available():
        raise RuntimeError("docker is required to inspect a task image")
    proc = _docker("image", "inspect", "--format", "{{.Id}}", tag, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"image not found: {tag}: {proc.stderr.strip()[:500]}")
    return proc.stdout.strip()


IMAGE_CACHE_POLICIES = ("reuse", "rebuild")
IMAGE_VISIBILITIES = ("local", "private")


def validate_image_policy(
    cache: str = "reuse",
    visibility: str = "local",
    namespace: str = "",
) -> tuple[str, str, str]:
    """Validate image cache/visibility controls and return normalized values.

    ``reuse`` is the safe default: a content-addressed image that already
    exists locally is not rebuilt. ``rebuild`` is explicit and uses
    ``--no-cache`` so the disclosure is honest (Docker's layer cache would
    otherwise make a "rebuild" look like a no-op).

    ``local`` keeps the plain content-addressed tag. ``private`` adds a local
    namespace prefix (never a push) so private task images cannot be confused
    with a public/shared registry tag. No code path pushes an image.
    """
    normalized_cache = str(cache or "reuse").strip().lower()
    if normalized_cache not in IMAGE_CACHE_POLICIES:
        raise ValueError(
            f"image cache must be one of {IMAGE_CACHE_POLICIES}, got {cache!r}"
        )
    normalized_visibility = str(visibility or "local").strip().lower()
    if normalized_visibility not in IMAGE_VISIBILITIES:
        raise ValueError(
            f"image visibility must be one of {IMAGE_VISIBILITIES}, got {visibility!r}"
        )
    normalized_namespace = str(namespace or "").strip().strip("/")
    if normalized_namespace and (
        ".." in normalized_namespace
        or any(char.isspace() for char in normalized_namespace)
        or normalized_namespace.startswith("-")
    ):
        raise ValueError(f"invalid image namespace: {namespace!r}")
    return normalized_cache, normalized_visibility, normalized_namespace


def image_reference(
    tag: str,
    *,
    visibility: str = "local",
    namespace: str = "",
) -> str:
    """Qualify an image tag for the selected visibility (local only)."""
    _, normalized_visibility, normalized_namespace = validate_image_policy(
        "reuse", visibility, namespace
    )
    if normalized_visibility == "local":
        return tag
    prefix = normalized_namespace or "benchy-private"
    return f"{prefix}/{tag}"


def build_image(
    *,
    build_context: str | Path,
    dockerfile: str | Path,
    image_tag: str = "",
    timeout: int = 3600,
    cache: str = "reuse",
    visibility: str = "local",
    namespace: str = "",
    labels: dict[str, str] | None = None,
) -> str:
    """Build (or reuse) a content-addressed task image.

    Terminal-Bench separates the agent image (`environment/Dockerfile`) from
    the verifier image (`tests/Dockerfile`). Both are real build contexts; a
    loader that only stores the base `FROM` line cannot run the task.

    ``cache="reuse"`` (default) returns an existing local image unchanged.
    ``cache="rebuild"`` forces a Docker build with ``--no-cache``. Neither
    policy pulls or pushes a registry image.
    """
    context = Path(build_context)
    dockerfile_path = Path(dockerfile)
    if not context.is_dir():
        raise FileNotFoundError(f"missing image build context: {context}")
    if not dockerfile_path.is_file():
        raise FileNotFoundError(f"missing Dockerfile: {dockerfile_path}")
    text = dockerfile_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        raise ValueError(f"empty Dockerfile: {dockerfile_path}")
    cache, visibility, _ = validate_image_policy(cache, visibility, namespace)

    from benchy.execution.factory import docker_available

    if not docker_available():
        raise RuntimeError(
            f"docker is required to build the task image for {context} "
            f"({dockerfile_path}); start Docker or use a task with a prebuilt image"
        )
    tag = image_tag or (
        "benchy-task-" + sha256_text(f"{context}:{text}:{hash_tree(context)}")[:16]
    )
    if cache == "reuse" and docker_image_exists(tag):
        return tag
    args = ["build", "-t", tag, "-f", str(dockerfile_path)]
    if cache == "rebuild":
        args.append("--no-cache")
    for key, value in sorted((labels or {}).items()):
        args.extend(["--label", f"{key}={value}"])
    args.append(str(context))
    proc = _docker(*args, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[-3000:]
        raise RuntimeError(f"image build failed for {dockerfile_path} ({tag}): {detail}")
    return tag


def build_spec(task: TaskDef, role: str) -> dict[str, Any]:
    """The declared build spec for the agent or verifier environment."""
    spec = dict((task.verification.get(role) or {}))
    if role == "agent" and not spec.get("dockerfile"):
        # Older/imported task definitions may carry the same build fields on
        # the environment block. Accept them, but keep one canonical shape.
        spec = {
            "build_context": task.environment.get("build_context"),
            "dockerfile": task.environment.get("dockerfile"),
            "image_tag": task.environment.get("image_tag"),
            "resources": spec.get("resources") or {},
        }
    return spec


def ensure_agent_image(task: TaskDef) -> str:
    spec = build_spec(task, "agent")
    if spec.get("dockerfile") and spec.get("build_context"):
        return build_image(
            build_context=str(spec["build_context"]),
            dockerfile=str(spec["dockerfile"]),
            image_tag=str(spec.get("image_tag") or ""),
        )
    return str(task.environment.get("base_image") or "python:3.12-slim")


def ensure_verifier_image(task: TaskDef) -> str:
    spec = build_spec(task, "verifier")
    if spec.get("dockerfile") and spec.get("build_context"):
        return build_image(
            build_context=str(spec["build_context"]),
            dockerfile=str(spec["dockerfile"]),
            image_tag=str(spec.get("image_tag") or ""),
        )
    return str(task.environment.get("base_image") or "python:3.12-slim")


def environment_spec_digest(task: TaskDef, *, include_images: bool = False) -> str:
    """Deterministic identity for a task environment and its build context.

    A missing or empty Dockerfile/build context is an error, never silently
    hashed as an empty string.
    """
    from benchy.hashing import sha256_json

    agent = build_spec(task, "agent")
    verifier = build_spec(task, "verifier")
    payload: dict[str, Any] = {
        "base_image": task.environment.get("base_image"),
        "workdir": task.environment.get("workdir"),
        "files": {
            str(key): sha256_text(str(value))
            for key, value in sorted((task.environment.get("files") or {}).items())
        },
        "setup": list(task.environment.get("setup") or []),
        "network": task.environment.get("network"),
        "resources": dict(task.resources),
    }
    for role, spec in (("agent", agent), ("verifier", verifier)):
        if not (spec.get("dockerfile") or spec.get("build_context")):
            continue
        dockerfile = Path(str(spec.get("dockerfile") or ""))
        context = Path(str(spec.get("build_context") or ""))
        if not dockerfile.is_file():
            raise FileNotFoundError(f"missing {role} Dockerfile: {dockerfile}")
        if not context.is_dir():
            raise FileNotFoundError(f"missing {role} build context: {context}")
        text = dockerfile.read_text(encoding="utf-8", errors="replace")
        if not text.strip():
            raise ValueError(f"empty {role} Dockerfile: {dockerfile}")
        record = {
            "dockerfile_sha256": sha256_text(text),
            "build_context_tree": hash_tree(context),
            "image_tag": spec.get("image_tag"),
        }
        if include_images:
            image = ensure_agent_image(task) if role == "agent" else ensure_verifier_image(task)
            record["image_id"] = image_identity(image)
        payload[role] = record
    return sha256_json(payload)


def write_group_file(group: Any, path: str, content: str | bytes) -> None:
    """Write a file at its declared (often absolute) path in a group."""
    if isinstance(group, LocalGroup):
        target = group.map_path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(str(content), encoding="utf-8")
    elif isinstance(content, bytes):
        group.put_bytes(str(path), content)
    else:
        group.put_text(str(path), str(content))


def decode_secret_file(value: Any) -> str | bytes:
    """Decode a gold/verifier file from the secret store.

    Text files are stored as strings. Binary gold fixtures (e.g. a reference
    PNG an oracle solve.py opens) are stored as ``{"encoding": "base64",
    "data": ...}`` because the store is JSON.
    """
    if isinstance(value, bytes):
        return value
    if isinstance(value, dict) and value.get("encoding") == "base64":
        return base64.b64decode(str(value.get("data") or ""))
    return str(value)


def secret_files(raw: Any) -> dict[str, str | bytes]:
    """Materialise a secret-store file map, preserving binary payloads."""
    return {str(path): decode_secret_file(value) for path, value in (raw or {}).items()}


def _artifact_excluded(relative: str, patterns: list[str]) -> bool:
    relative = relative.replace("\\", "/").lstrip("./")
    for raw_pattern in patterns:
        pattern = str(raw_pattern).replace("\\", "/")
        while pattern.startswith("./"):
            pattern = pattern[2:]
        if not pattern:
            continue
        if "/" in pattern:
            if fnmatch.fnmatch(relative, pattern) or relative.startswith(
                pattern.rstrip("/") + "/"
            ):
                return True
        elif any(fnmatch.fnmatch(part, pattern) for part in relative.split("/")):
            return True
    return False


def artifact_specs(task: TaskDef) -> list[dict[str, Any]]:
    """Declared artifact sources, excluding unsupported auxiliary services."""
    specs = task.verification.get("artifact_specs")
    if isinstance(specs, list) and specs:
        return [dict(spec) for spec in specs if isinstance(spec, dict)]
    return [
        {"source": str(declared), "exclude": []}
        for declared in (task.verification.get("copy_paths") or [])
    ]


def collect_task_artifacts(
    group: Any, task: TaskDef, staging: Path
) -> tuple[dict[str, str | bytes], list[str]]:
    """Copy declared artifact paths out of an agent group into a text map.

    Keys retain the declared absolute path (e.g. ``/app/app/events.py``) so the
    verifier sees exactly the path the task scores. Binary files are preserved
    as bytes; replacing them with a placeholder would corrupt the verifier's
    input. Harbor artifact mappings are honoured: ``source`` is copied and its
    ``exclude`` globs are dropped before the verifier sees the tree.
    """
    artifacts: dict[str, str | bytes] = {}
    missing: list[str] = []
    for spec in artifact_specs(task):
        raw = str(spec.get("source") or "")
        service = spec.get("service")
        if service:
            missing.append(
                f"{raw} (service={service!r}: multi-container artifact "
                "collection is unsupported)"
            )
            continue
        excludes = [str(item) for item in (spec.get("exclude") or [])]
        try:
            copied = group.copy_out(raw, str(staging))
        except Exception as exc:  # noqa: BLE001 - report, never crash the gate
            copied = []
            missing.append(f"{raw} ({exc})")
        if not copied:
            missing.append(raw)
        declared_rel = safe_relative(raw)
        for relative in copied:
            path = staging / relative
            if not path.is_file():
                continue
            normalized = relative
            if normalized.startswith("workspace/"):
                normalized = normalized[len("workspace/") :]
            if raw.startswith("/") and not raw.startswith("/workspace"):
                suffix = (
                    normalized[len(declared_rel) :].lstrip("/")
                    if normalized.startswith(declared_rel)
                    else normalized
                )
                key = raw.rstrip("/") + (f"/{suffix}" if suffix else "")
            else:
                suffix = normalized
                key = normalized
            if excludes and _artifact_excluded(suffix, excludes):
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                artifacts[key] = path.read_bytes()
            else:
                artifacts[key] = text
    return artifacts, missing


@dataclass
class RepeatResult:
    repeat: int
    verdict: Verdict
    exit_code: int
    output: str
    duration_s: float
    command: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repeat": self.repeat,
            "verdict": self.verdict.value,
            "exit_code": self.exit_code,
            "output": self.output[-20000:],
            "duration_s": round(self.duration_s, 3),
            "command": self.command,
            "detail": self.detail,
        }


@dataclass
class VerificationOutcome:
    verdict: Optional[Verdict]
    failure_class: FailureClass
    excluded: bool
    confidence: str
    repeats: list[RepeatResult]
    tampered: list[str] = field(default_factory=list)
    environment_digest: str = ""
    detail: str = ""

    @property
    def agreement(self) -> str:
        return self.confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value if self.verdict else None,
            "failure_class": self.failure_class.value,
            "excluded": self.excluded,
            "confidence": self.confidence,
            "agreement": self.confidence,
            "repeats": [r.to_dict() for r in self.repeats],
            "tampered": list(self.tampered),
            "environment_digest": self.environment_digest,
            "detail": self.detail,
        }


def _parse_verdict_file(text: str) -> Optional[Verdict]:
    value = text.strip().lower()
    if value in {"1", "1.0", "true", "pass", "passed", "ok", "success"}:
        return Verdict.PASS
    if value in {"0", "0.0", "false", "fail", "failed", "error"}:
        return Verdict.FAIL
    try:
        number = float(value.splitlines()[0])
        return Verdict.PASS if number > 0 else Verdict.FAIL
    except (ValueError, IndexError):
        return None


class VerificationService:
    def __init__(self, settings: Settings, store: Store, groups: GroupManager):
        self.settings = settings
        self.store = store
        self.groups = groups

    def run(
        self,
        *,
        run_id: str,
        trial_id: str,
        task: TaskDef,
        secrets: dict[str, Any],
        patch: str = "",
        artifacts: Optional[dict[str, str | bytes]] = None,
        repeats: int = 2,
        manifest_hash: str = "",
        flaky_sequence: Optional[list[str]] = None,
        timeout_s: int | None = None,
    ) -> VerificationOutcome:
        artifacts = artifacts or {}
        verification = task.verification or {}
        mode = str(verification.get("mode") or task.verifier_mode)
        command = str(verification.get("command") or verification.get("verify_command") or "true")
        timeout = int(timeout_s or verification.get("timeout_s") or 300)
        verifier_files = {
            str(k): str(v) for k, v in (secrets.get("verifier_files") or {}).items()
        }
        baseline_files = {
            str(k): str(v) for k, v in (task.environment.get("files") or {}).items()
        }
        verifier_spec = dict(verification.get("verifier") or {})
        verifier_build = bool(verifier_spec.get("dockerfile") and verifier_spec.get("build_context"))
        verifier_image = ""
        verifier_workdir = str(
            verifier_spec.get("workdir")
            or task.environment.get("workdir")
            or "/workspace"
        )
        setup_error = ""
        if verifier_build:
            try:
                verifier_image = ensure_verifier_image(task)
            except Exception as exc:  # noqa: BLE001 - a broken verifier image is a gate failure
                setup_error = f"verifier image unavailable: {type(exc).__name__}: {exc}"
        verifier_resources = dict(verifier_spec.get("resources") or {})
        environment_digest = ""
        results: list[RepeatResult] = []
        tampered: list[str] = []

        for index in range(1, max(1, repeats) + 1):
            started = time.time()
            if setup_error:
                results.append(
                    RepeatResult(
                        repeat=index,
                        verdict=Verdict.ERROR,
                        exit_code=1,
                        output=setup_error,
                        duration_s=time.time() - started,
                        command=command,
                        detail=f"mode={mode} verifier_image=none",
                    )
                )
                continue
            base_image = (
                verifier_image
                if verifier_build
                else str(task.environment.get("base_image") or "python:3.12-slim")
            )
            workdir = verifier_workdir if verifier_build else str(
                task.environment.get("workdir") or "/workspace"
            )
            try:
                group = self.groups.create(
                    run_id=run_id,
                    trial_id=trial_id,
                    purpose=f"verifier-{index}",
                    recipe_id=f"verify-{task.task_id}-{index}",
                    environment={"base_image": base_image, "workdir": workdir},
                    resources={
                        "cpus": verifier_resources.get(
                            "cpus", task.resources.get("cpus", 1.0)
                        ),
                        "memory_mb": verifier_resources.get(
                            "memory_mb", task.resources.get("memory_mb", 512)
                        ),
                        "timeout_s": timeout,
                    },
                    seed_files={} if verifier_build else baseline_files,
                    # A patch-mode verifier applies the collected diff with
                    # `git apply`; the image must ship git or every repeat is
                    # an ERROR that hides the model's actual verdict.
                    requires_patch=mode == "patch",
                )
            except Exception as exc:  # noqa: BLE001 - create failure is an infra verdict
                results.append(
                    RepeatResult(
                        repeat=index,
                        verdict=Verdict.ERROR,
                        exit_code=1,
                        output=f"verifier sandbox creation failed: {exc}",
                        duration_s=time.time() - started,
                        command=command,
                        detail=f"mode={mode}",
                    )
                )
                continue
            try:
                if mode == "patch" and patch:
                    try:
                        group.apply_patch(patch)
                    except Exception as exc:
                        results.append(
                            RepeatResult(
                                repeat=index,
                                verdict=Verdict.ERROR,
                                exit_code=1,
                                output=f"patch apply failed: {exc}",
                                duration_s=time.time() - started,
                                command="<apply patch>",
                            )
                        )
                        continue
                elif mode == "artifact":
                    # Artifacts keep their declared absolute path: a
                    # Terminal-Bench verifier scores /app/app, not whatever
                    # happens to be inside a fresh workspace.
                    for relative, content in artifacts.items():
                        if content is not None:
                            write_group_file(group, relative, content)
                # Gold/verifier material is written AFTER the agent patch so a
                # tampered workspace cannot influence grading. A separate
                # tests/Dockerfile image already owns /tests; never overwrite
                # it with agent- or secret-supplied material.
                if not verifier_build:
                    for relative, content in verifier_files.items():
                        group.put_text(relative, content)
                # Tamper forensics: compare agent-visible baseline to what the
                # verifier was given is the executor's job; here we record files
                # that overlap protected material and were changed.
                for path in verifier_files:
                    if path in baseline_files and path in artifacts:
                        tampered.append(path)

                if verifier_build:
                    try:
                        group.exec("mkdir -p /logs/verifier", timeout=60, env={})
                    except Exception:
                        pass
                try:
                    result = group.exec(
                        command,
                        cwd=workdir if verifier_build else group.workspace,
                        timeout=timeout,
                        env={},
                        stdin_closed=True,
                    )
                    output = result.stdout + (("\n" + result.stderr) if result.stderr else "")
                    exit_code = result.exit_code
                except Exception as exc:  # timeout/OOM/destroyed
                    output = f"verifier execution failed: {exc}"
                    exit_code = 124
                verdict_file = verification.get("verdict_file") or verification.get("reward_file")
                verdict: Optional[Verdict] = None
                if verdict_file:
                    try:
                        if group.exists(str(verdict_file)):
                            verdict = _parse_verdict_file(group.get_text(str(verdict_file)))
                    except Exception:
                        verdict = None
                if verdict is None:
                    verdict = Verdict.PASS if exit_code == 0 else Verdict.FAIL
                if flaky_sequence:
                    override = flaky_sequence[(index - 1) % len(flaky_sequence)]
                    verdict = Verdict(override)
                    output += f"\n[planted verifier instability: repeat {index} -> {override}]"
                results.append(
                    RepeatResult(
                        repeat=index,
                        verdict=verdict,
                        exit_code=exit_code,
                        output=output,
                        duration_s=time.time() - started,
                        command=command,
                        detail=(
                            f"mode={mode} verifier_image={verifier_image}"
                            if verifier_build
                            else f"mode={mode}"
                        ),
                    )
                )
                if index == 1 and hasattr(group, "tree_hash"):
                    try:
                        environment_digest = group.tree_hash()
                    except Exception:
                        environment_digest = ""
            finally:
                self.groups.destroy(group)

        verdicts = [result.verdict for result in results]
        passes = sum(1 for verdict in verdicts if verdict is Verdict.PASS)
        fails = sum(1 for verdict in verdicts if verdict is Verdict.FAIL)
        errors = sum(1 for verdict in verdicts if verdict is Verdict.ERROR)
        confidence = f"{passes}/{len(verdicts)} PASS"
        if len(set(verdicts)) > 1:
            return VerificationOutcome(
                verdict=None,
                failure_class=FailureClass.VERIFIER_UNSTABLE,
                excluded=True,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
                detail="verifier repeats disagree on identical artifacts",
            )
        if verdicts and all(v is Verdict.PASS for v in verdicts):
            return VerificationOutcome(
                verdict=Verdict.PASS,
                failure_class=FailureClass.NONE,
                excluded=False,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
            )
        if verdicts and all(v is Verdict.FAIL for v in verdicts):
            return VerificationOutcome(
                verdict=Verdict.FAIL,
                failure_class=FailureClass.MODEL_FAIL,
                excluded=False,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
                detail="verifier failed reproducibly",
            )
        return VerificationOutcome(
            verdict=None,
            failure_class=FailureClass.INFRA_ENV,
            excluded=True,
            confidence=confidence,
            repeats=results,
            tampered=tampered,
            environment_digest=environment_digest,
            detail="verifier could not produce a judgement",
        )
