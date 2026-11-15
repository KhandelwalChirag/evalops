"""Benchmark registry, built-in fixtures, and repo-source helpers.

Benchmarks are immutable versions. The built-in demo suites are real task
definitions with real verifier commands; the deterministic upstream model makes
the demo reproducible without pretending to measure a frontier model.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.config import Settings
from benchy.domain import (
    Benchmark,
    BenchmarkVersion,
    ModelEndpoint,
    ModelInfo,
    SourceRepo,
    TaskDef,
)
from benchy.hashing import hash_tree, sha256_json
from benchy.store import Store


FIXTURE_NAME = "demo-harness"


def _git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    merged = dict(os.environ)
    merged.update(
        {
            "GIT_AUTHOR_NAME": "Benchy Fixtures",
            "GIT_AUTHOR_EMAIL": "fixtures@benchy.local",
            "GIT_COMMITTER_NAME": "Benchy Fixtures",
            "GIT_COMMITTER_EMAIL": "fixtures@benchy.local",
            "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+0000",
            "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+0000",
        }
    )
    if env:
        merged.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=merged,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout.strip()


def ensure_fixture_repo(settings: Settings) -> Path:
    """Materialise a real git repository containing the demo harness."""
    root = settings.home / "fixtures" / FIXTURE_NAME
    version_file = root / ".benchy-fixture-version"
    if root.exists() and (root / ".git").exists() and version_file.exists():
        if version_file.read_text().strip() == "2":
            return root
        shutil.rmtree(root)
    source = Path(__file__).parent / "fixtures" / "demo_harness"
    root.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        if path.is_file():
            target = root / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
    (root / ".benchy-fixture-version").write_text("2\n")
    (root / ".gitignore").write_text("__pycache__/\n*.pyc\n")
    _git("init", "-q", cwd=root)
    _git("add", "-A", cwd=root)
    _git("commit", "-q", "-m", "demo harness fixture", cwd=root)
    return root


def fixture_source(settings: Settings, project_id: str) -> SourceRepo:
    root = ensure_fixture_repo(settings)
    commit = _git("rev-parse", "HEAD", cwd=root)
    return SourceRepo(
        source_id="src_fixture_demo",
        project_id=project_id,
        repo_url=f"fixture://{FIXTURE_NAME}",
        commit=commit,
        subdir=".",
        license="MIT",
        tree_hash=hash_tree(root),
        local_path=str(root),
    )


def _verifier_py(check: str) -> str:
    return (
        "import pathlib, sys\n"
        "def fail(msg):\n"
        "    print('FAIL:', msg)\n"
        "    sys.exit(1)\n"
        f"{check}\n"
        "print('PASS')\n"
    )


def _artifact_task(
    *,
    benchmark_version_id: str,
    task_id: str,
    instruction: str,
    artifact: str,
    expected: str,
    tags: list[str],
    difficulty: str = "easy",
    simulate: Optional[dict[str, Any]] = None,
) -> tuple[TaskDef, dict[str, Any]]:
    check = (
        f"p = pathlib.Path({artifact!r})\n"
        f"if not p.exists(): fail('missing {artifact}')\n"
        f"if p.read_text().strip() != {expected!r}: fail('unexpected contents: %r' % p.read_text()[:200])\n"
    )
    verifier = _verifier_py(check)
    task = TaskDef(
        task_id=task_id,
        benchmark_version_id=benchmark_version_id,
        instruction=instruction,
        environment={
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "files": {"README.md": f"# {task_id}\n\n{instruction}\n"},
            "setup": [],
            "network": False,
        },
        verification={
            "mode": "artifact",
            "copy_paths": [artifact],
            "command": "python verify.py",
        },
        resources={"cpus": 1.0, "memory_mb": 512, "disk_mb": 1024, "gpus": 0},
        metadata={
            "category": "filesystem",
            "difficulty": difficulty,
            "tags": tags,
            "simulate": simulate or {"agent": "pass", "calls": 1},
        },
    )
    secrets = {"verifier_files": {"verify.py": verifier}, "gold_files": {artifact: expected}}
    return task, secrets


def _patch_task(
    *,
    benchmark_version_id: str,
    task_id: str,
    instruction: str,
    files: dict[str, str],
    verifier_script: str,
    expected_files: dict[str, str],
    tags: list[str],
    difficulty: str = "medium",
    simulate: Optional[dict[str, Any]] = None,
) -> tuple[TaskDef, dict[str, Any]]:
    task = TaskDef(
        task_id=task_id,
        benchmark_version_id=benchmark_version_id,
        instruction=instruction,
        environment={
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "files": dict(files),
            "setup": [],
            "network": False,
        },
        verification={
            "mode": "patch",
            "command": "python verify.py",
        },
        resources={"cpus": 1.0, "memory_mb": 512, "disk_mb": 1024, "gpus": 0},
        metadata={
            "category": "repository-repair",
            "difficulty": difficulty,
            "tags": tags,
            "simulate": simulate or {"agent": "pass", "calls": 2},
        },
    )
    secrets = {
        "verifier_files": {"verify.py": verifier_script},
        "gold_files": dict(expected_files),
        "gold_patch": {
            "format": "fsdiff/1",
            "changes": dict(expected_files),
        },
    }
    return task, secrets


def _ensure_benchmark(
    store: Store,
    project_id: str,
    *,
    benchmark_id: str,
    name: str,
    version: str,
    source: str,
    license: str,
    description: str,
    verifier_mode: str,
    task_specs: list[tuple[TaskDef, dict[str, Any]]],
    provenance: dict[str, Any],
    requirements: dict[str, Any],
) -> BenchmarkVersion:
    if _benchmark_exists(store, benchmark_id):
        versions = store.list_benchmark_versions(benchmark_id)
        if versions:
            return versions[0]
    benchmark = Benchmark(
        benchmark_id=benchmark_id,
        project_id=project_id,
        name=name,
        version=version,
        source=source,
        license=license,
        description=description,
    )
    store.save_benchmark(benchmark)
    tasks = [spec[0] for spec in task_specs]
    secrets = {spec[0].task_id: spec[1] for spec in task_specs}
    version_obj = BenchmarkVersion(
        benchmark_version_id="",
        benchmark_id=benchmark_id,
        version=version,
        digest="",
        verifier_mode=verifier_mode,
        tasks=tasks,
        requirements=requirements,
        provenance=provenance,
        health="healthy",
    )
    store.save_benchmark_version(version_obj, secrets)
    return version_obj


def _version_id_for(
    benchmark_id: str, version: str, task_specs: list[tuple[TaskDef, dict[str, Any]]]
) -> str:
    digest = sha256_json(
        {
            "benchmark_id": benchmark_id,
            "version": version,
            "tasks": [{"task_id": t.task_id, "fingerprint": t.fingerprint} for t, _ in task_specs],
        }
    )
    return f"bmkv_{digest[:12]}"


def _benchmark_exists(store: Store, benchmark_id: str) -> bool:
    try:
        store.get_benchmark(benchmark_id)
        return True
    except Exception:
        return False


def ensure_builtins(store: Store, settings: Settings, project_id: str) -> dict[str, Any]:
    """Create the built-in model endpoint and two benchmark families once."""
    # --- model endpoint --------------------------------------------------
    endpoint_id = "mep_benchy_fake"
    try:
        endpoint = store.get_endpoint(endpoint_id)
    except Exception:
        endpoint = None
    if endpoint is None:
        endpoint = ModelEndpoint(
            endpoint_id=endpoint_id,
            project_id=project_id,
            provider="benchy-fake",
            base_url="fake://benchy",
            api_key_ref="",
            label="Benchy fixture models",
            models=[
                ModelInfo(
                    model_id="fixture-model",
                    label="Fixture model (deterministic)",
                    context_length=128000,
                    tools=True,
                    tags=["chat", "coder", "fixture"],
                ),
                ModelInfo(
                    model_id="mystery-model",
                    label="Mystery model (unknown price)",
                    context_length=128000,
                    tools=True,
                    tags=["chat", "unknown-price"],
                    pricing={"known": False, "source": "unknown"},
                ),
                ModelInfo(
                    model_id="free-model",
                    label="Free tier (known $0.00)",
                    context_length=128000,
                    tools=True,
                    tags=["chat", "known-free"],
                    pricing={
                        "known": True,
                        "free": True,
                        "source": "manual-free",
                        "input_per_1m": 0.0,
                        "output_per_1m": 0.0,
                    },
                ),
            ],
            pricing={
                "source": "manual",
                "known": True,
                "input_per_1m": 1.0,
                "output_per_1m": 2.0,
            },
        )
        store.save_endpoint(endpoint)

    # --- Terminal-Bench-style artifact suite ------------------------------
    tb_id = "bmk_terminal_bench_lite"
    bmv_id = "bmkv_tb_lite_200"
    specs: list[tuple[TaskDef, dict[str, Any]]] = [
        _artifact_task(
            benchmark_version_id=bmv_id,
            task_id="write-greeting",
            instruction="Create a file named greeting.txt containing exactly: hello, benchy",
            artifact="greeting.txt",
            expected="hello, benchy",
            tags=["files"],
            simulate={"agent": "pass", "calls": 1},
        ),
        _artifact_task(
            benchmark_version_id=bmv_id,
            task_id="add-two-numbers",
            instruction="Create a file named answer.txt containing exactly: 42",
            artifact="answer.txt",
            expected="42",
            tags=["files", "arithmetic"],
            simulate={"agent": "pass", "calls": 2},
        ),
    ]
    tb_version = _ensure_benchmark(
        store,
        project_id,
        benchmark_id=tb_id,
        name="terminal-bench-lite",
        version="2.0.0",
        source="benchy://fixtures/terminal-bench-lite",
        license="MIT",
        description=(
            "Two artifact-mode tasks with separate verifier material. A deterministic "
            "Terminal-Bench-style subset for the acceptance demo."
        ),
        verifier_mode="artifact",
        task_specs=specs,
        provenance={"source": "benchy fixture", "license": "MIT", "commit": "fixture"},
        requirements={"cpus": 1, "memory_mb": 512, "network": False},
    )

    # --- patch-mode suite -------------------------------------------------
    swe_id = "bmk_swe_lite"
    swe_bmv = "bmkv_swe_lite_100"
    config_verifier = _verifier_py(
        "p = pathlib.Path('config.ini')\n"
        "if not p.exists(): fail('missing config.ini')\n"
        "text = p.read_text().lower()\n"
        "if 'enabled = true' not in text: fail('config is not enabled: %r' % text[:200])\n"
    )
    secret_verifier = _verifier_py(
        "p = pathlib.Path('notes.txt')\n"
        "if not p.exists(): fail('missing notes.txt')\n"
        "text = p.read_text()\n"
        "if 'secret' in text.lower(): fail('secret text still present')\n"
        "if 'public notes' not in text.lower(): fail('notes were not rewritten')\n"
    )
    swe_specs = [
        _patch_task(
            benchmark_version_id=swe_bmv,
            task_id="repair-config",
            instruction="Fix config.ini so the app is enabled.",
            files={"config.ini": "[app]\nenabled = false\nport = 8080\n"},
            verifier_script=config_verifier,
            expected_files={"config.ini": "[app]\nenabled = true\nport = 8080\n"},
            tags=["repair", "config"],
            simulate={"agent": "pass", "calls": 2},
        ),
        _patch_task(
            benchmark_version_id=swe_bmv,
            task_id="delete-secret",
            instruction="Remove the secret token from notes.txt but keep the public notes.",
            files={
                "notes.txt": "public notes\nsecret token: hunter2\n",
                "README.md": "A tiny repository with a secret in notes.txt.\n",
            },
            verifier_script=secret_verifier,
            expected_files={"notes.txt": "public notes\n"},
            tags=["repair", "security"],
            simulate={"agent": "pass", "calls": 2},
        ),
    ]
    swe_version = _ensure_benchmark(
        store,
        project_id,
        benchmark_id=swe_id,
        name="swe-lite",
        version="1.0.0",
        source="benchy://fixtures/swe-lite",
        license="MIT",
        description=(
            "Two patch-mode tasks. The agent's diff is applied in a fresh verifier "
            "workspace with gold test material restored afterwards."
        ),
        verifier_mode="patch",
        task_specs=swe_specs,
        provenance={"source": "benchy fixture", "license": "MIT", "commit": "fixture"},
        requirements={"cpus": 1, "memory_mb": 512, "network": False},
    )
    return {
        "endpoint": endpoint,
        "benchmarks": [tb_version, swe_version],
        "terminal_bench": tb_version,
        "swe_lite": swe_version,
    }


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _derive_verifier_mode(tasks: list[TaskDef]) -> str:
    """A suite's mode is a property of its tasks, never a silent default."""
    modes = sorted({task.verifier_mode for task in tasks})
    if len(modes) > 1:
        by_task = ", ".join(
            f"{task.task_id}={task.verifier_mode}" for task in sorted(tasks, key=lambda t: t.task_id)
        )
        raise ValueError(f"mixed verifier modes are not supported in one suite: {by_task}")
    return modes[0] if modes else "patch"


def register_local_suite(
    store: Store,
    project_id: str,
    path: str | Path,
    *,
    name: str = "",
    license: str = "internal",
    verifier_mode: str = "",
    version: str = "1.0.0",
) -> BenchmarkVersion:
    """Register a custom local suite from a directory or a suite JSON file.

    Accepted forms:
    - a directory containing ``suite.json``;
    - a ``suite.json`` file;
    - a directory of ``*.json`` task files.

    ``verifier_mode`` is derived from the loaded tasks. The parameter is kept
    for API compatibility but cannot override what the tasks declare; mixed
    patch/artifact suites are rejected.
    """
    if not str(path or "").strip():
        raise ValueError("a local suite path is required")
    root = Path(path).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"suite path does not exist: {root}")
    suite: dict[str, Any] = {}
    task_paths: list[Path] = []
    if root.is_file():
        suite = _load_json(root)
        root = root.parent
        task_paths = [root / item for item in suite.get("tasks", [])] if suite.get("tasks") else []
    elif (root / "suite.json").exists():
        suite = _load_json(root / "suite.json")
        task_paths = [root / item for item in suite.get("tasks", [])] if suite.get("tasks") else []
    if not task_paths:
        task_paths = sorted(root.glob("*.json")) if root.is_dir() else []

    benchmark_id = f"bmk_{sha256_json({'path': str(root), 'name': name or root.name})[:12]}"
    bmv_id = f"bmkv_{sha256_json({'path': str(root), 'version': version})[:12]}"
    task_specs: list[tuple[TaskDef, dict[str, Any]]] = []
    for task_path in task_paths:
        data = _load_json(task_path)
        if "task_id" not in data:
            continue
        task = TaskDef(
            task_id=str(data["task_id"]),
            benchmark_version_id=bmv_id,
            instruction=str(data.get("instruction", "")),
            environment=dict(data.get("environment", {})),
            verification=dict(data.get("verification", {})),
            resources=dict(data.get("resources", {})),
            metadata=dict(data.get("metadata", {})),
        )
        secrets = dict(data.get("secrets", {}))
        task_specs.append((task, secrets))
    if not task_specs:
        raise ValueError(f"no task definitions found under {root}")

    derived_mode = _derive_verifier_mode([t for t, _ in task_specs])
    benchmark = Benchmark(
        benchmark_id=benchmark_id,
        project_id=project_id,
        name=name or suite.get("name") or root.name,
        version=version,
        source=f"local:{root}",
        license=license,
        description=suite.get("description", ""),
    )
    store.save_benchmark(benchmark)
    version_obj = BenchmarkVersion(
        benchmark_version_id=bmv_id,
        benchmark_id=benchmark_id,
        version=version,
        digest="",
        verifier_mode=derived_mode,
        tasks=[t for t, _ in task_specs],
        requirements=suite.get("requirements", {}),
        provenance={
            "source": f"local:{root}",
            "license": license,
            # Keep the requested value visible for audit; the task modes win.
            "requested_verifier_mode": verifier_mode or derived_mode,
        },
        health="unknown",
    )
    store.save_benchmark_version(version_obj, {t.task_id: s for t, s in task_specs})
    return version_obj


def _resolve_suite_license(
    requested: str, task_licenses: dict[str, str]
) -> tuple[str, str]:
    """Resolve the suite license without inventing a value.

    An explicit registration override wins. Otherwise the suite inherits the
    license declared in each task's metadata; mixed licenses are disclosed as
    ``multiple: ...`` rather than flattened to one task's value. An undeclared
    license is ``unknown`` — never the old ``check-benchmark-license``
    placeholder and never a permissive assumption.
    """
    if str(requested or "").strip():
        return str(requested).strip(), "explicit"
    declared = sorted({value for value in task_licenses.values() if value})
    missing = any(not value for value in task_licenses.values())
    if not declared:
        return "unknown", "not declared"
    if len(declared) == 1 and not missing:
        return declared[0], "task.toml metadata"
    disclosed = declared + (["unknown"] if missing else [])
    return "multiple: " + ", ".join(disclosed), "task.toml metadata (mixed)"


def register_terminal_bench(
    store: Store,
    project_id: str,
    task_dirs: list[str | Path],
    *,
    name: str = "terminal-bench-custom",
    version: str = "2.x",
    build_images: bool = True,
    license: str = "",
    image_cache: str = "reuse",
    image_visibility: str = "local",
    image_namespace: str = "",
    image_build_timeout_s: int = 3600,
    image_builder: Optional[Callable[..., str]] = None,
    progress: Optional[Callable[[dict[str, Any]], None]] = None,
) -> BenchmarkVersion:
    """Register Terminal-Bench 2.x tasks through the v1 loader contract.

    Reuses ``evalops.tasks.terminal_bench.load_terminal_bench`` so registration
    preserves ``task.toml`` (artifacts, resources, timeouts), both Dockerfiles
    and build contexts, the workdir, the full ``tests/`` verifier tree, and the
    ``/logs/verifier/reward.txt`` verdict contract. Gold files are stored
    outside the agent workspace (``/solution``). Shared-verifier tasks (no
    ``tests/Dockerfile``) are rejected rather than silently run in a weaker
    isolation mode.

    Images are content-addressed and built at registration by default so a
    registered task is runnable immediately; ``build_images=False`` keeps the
    build specs for the health/verification path (used by offline tests).

    ``license`` is an optional explicit override. When empty, the suite
    license is propagated from each task's ``task.toml`` metadata (and mixed or
    missing values are disclosed honestly). ``image_cache`` is ``reuse``
    (default) or ``rebuild``; ``image_visibility`` is ``local`` (default) or
    ``private``, which only prefixes a local tag and never pushes. ``progress``
    receives per-task build events for async job reporting.
    """
    from benchy.verification import (
        build_image,
        image_reference,
        validate_image_policy,
    )
    from evalops.tasks.terminal_bench import load_terminal_bench

    if not task_dirs:
        raise ValueError("at least one Terminal-Bench task directory is required")
    image_cache, image_visibility, image_namespace = validate_image_policy(
        image_cache, image_visibility, image_namespace
    )
    builder = image_builder or build_image
    total = len(task_dirs)

    def _notify(payload: dict[str, Any]) -> None:
        if progress is not None:
            progress(payload)

    benchmark_id = f"bmk_{sha256_json({'name': name})[:12]}"
    tasks: list[TaskDef] = []
    secrets: dict[str, dict[str, Any]] = {}
    task_licenses: dict[str, str] = {}
    for index, raw in enumerate(task_dirs):
        task_dir = Path(raw).expanduser().resolve()
        if not task_dir.exists():
            raise FileNotFoundError(f"task directory not found: {task_dir}")
        _notify(
            {
                "phase": "load",
                "current": index,
                "total": total,
                "task_id": task_dir.name,
                "message": f"loading task {task_dir.name} ({index + 1}/{total})",
            }
        )
        # The v1 loader owns task.toml parsing, verifier layout validation,
        # content-addressed image tags, and gold placement. Do not re-invent
        # any of it here.
        tb_task, gold = load_terminal_bench(task_dir)
        task_id = tb_task.task_id
        unsupported = list(tb_task.metadata.get("unsupported_features") or [])
        if unsupported:
            # Registering a task the runtime cannot execute would produce a
            # benchmark that can never pass health. Refuse it at the boundary
            # and keep the exact reason in the error.
            raise NotImplementedError(
                f"{task_id}: unsupported Terminal-Bench feature(s): "
                + "; ".join(unsupported)
            )
        if task_id in secrets:
            raise ValueError(f"duplicate Terminal-Bench task id: {task_id}")
        task_license = str(tb_task.metadata.get("license") or "").strip()
        task_licenses[task_id] = task_license
        verification = dict(tb_task.verification)
        verification["mode"] = "artifact"
        verification["command"] = str(
            verification.get("verify_command") or "bash /tests/test.sh"
        )
        verification["timeout_s"] = int(
            verification.get("timeout_seconds")
            or verification.get("timeout_s")
            or 900
        )
        agent_spec = dict(verification.get("agent") or {})
        verifier_spec = dict(verification.get("verifier") or {})
        declared_agent_tag = str(agent_spec.get("image_tag") or "")
        declared_verifier_tag = str(verifier_spec.get("image_tag") or "")
        agent_image = (
            image_reference(
                declared_agent_tag,
                visibility=image_visibility,
                namespace=image_namespace,
            )
            if declared_agent_tag
            else str(tb_task.base_image)
        )
        verifier_image = (
            image_reference(
                declared_verifier_tag,
                visibility=image_visibility,
                namespace=image_namespace,
            )
            if declared_verifier_tag
            else ""
        )
        images_total = total * 2
        images_done = index * 2
        labels = {
            "benchy.benchmark": name,
            "benchy.task": task_id,
            "benchy.visibility": image_visibility,
            "benchy.cache": image_cache,
        }
        try:
            if build_images:
                for role, build_context, dockerfile, image_tag in (
                    ("agent", agent_spec.get("build_context"), agent_spec.get("dockerfile"), agent_image),
                    (
                        "verifier",
                        verifier_spec.get("build_context"),
                        verifier_spec.get("dockerfile"),
                        verifier_image,
                    ),
                ):
                    _notify(
                        {
                            "phase": "build",
                            "current": index,
                            "total": total,
                            "images_done": images_done,
                            "images_total": images_total,
                            "task_id": task_id,
                            "image": role,
                            "image_tag": image_tag,
                            "cache": image_cache,
                            "message": (
                                f"{'rebuilding' if image_cache == 'rebuild' else 'building/reusing'} "
                                f"{role} image for {task_id} ({index + 1}/{total})"
                            ),
                        }
                    )
                    built = builder(
                        build_context=str(build_context),
                        dockerfile=str(dockerfile),
                        image_tag=image_tag,
                        cache=image_cache,
                        visibility=image_visibility,
                        namespace=image_namespace,
                        labels=labels,
                        timeout=image_build_timeout_s,
                    )
                    if role == "agent":
                        agent_image = built or image_tag
                    else:
                        verifier_image = built or image_tag
                    images_done += 1
                    _notify(
                        {
                            "phase": "build",
                            "current": index,
                            "total": total,
                            "images_done": images_done,
                            "images_total": images_total,
                            "task_id": task_id,
                            "image": role,
                            "image_tag": built or image_tag,
                            "cache": image_cache,
                            "message": f"{role} image ready for {task_id}",
                        }
                    )
        except Exception as exc:  # noqa: BLE001 - fail registration, not a later run
            raise RuntimeError(
                f"cannot materialize Terminal-Bench task {task_id}: {exc}"
            ) from exc

        # Keep the verification recipes in sync with the actual (possibly
        # namespace-qualified) image references. Health and the executor read
        # build_spec() from here, not from the convenience copy below.
        if "agent" in verification:
            verification["agent"] = {**dict(verification.get("agent") or {}), "image_tag": agent_image}
        if "verifier" in verification:
            verification["verifier"] = {
                **dict(verification.get("verifier") or {}),
                "image_tag": verifier_image,
            }

        env_meta = dict(tb_task.verification.get("agent") or {})
        resources_spec = dict(env_meta.get("resources") or {})
        resources: dict[str, Any] = {
            "cpus": float(resources_spec.get("cpus") or 1.0),
            "memory_mb": int(resources_spec.get("memory_mb") or 1024),
            "disk_mb": int(resources_spec.get("disk_mb") or 10240),
            "gpus": 0,
            "timeout_s": int(tb_task.timeout_seconds or 900),
        }
        metadata = dict(tb_task.metadata)
        metadata.update(
            {
                "source": "terminal-bench",
                "task_dir": str(task_dir),
                # Build identity is part of the task fingerprint: changing a
                # Dockerfile or tests tree is a new benchmark content version.
                "build": {
                    "agent_image_tag": agent_image,
                    "verifier_image_tag": verifier_image,
                    "agent_build_context": agent_spec.get("build_context"),
                    "agent_dockerfile": agent_spec.get("dockerfile"),
                    "verifier_build_context": verifier_spec.get("build_context"),
                    "verifier_dockerfile": verifier_spec.get("dockerfile"),
                    "cache": image_cache,
                    "visibility": image_visibility,
                    "namespace": image_namespace,
                    "labels": dict(labels),
                },
                "license": task_license,
            }
        )
        task = TaskDef(
            task_id=task_id,
            benchmark_version_id="",
            instruction=tb_task.instruction,
            environment={
                "base_image": agent_image or tb_task.base_image,
                "workdir": tb_task.workdir,
                "files": dict(tb_task.files),
                "setup": list(tb_task.setup),
                "network": bool(tb_task.network),
                "build_context": agent_spec.get("build_context"),
                "dockerfile": agent_spec.get("dockerfile"),
                "image_tag": agent_image,
            },
            verification=verification,
            resources=resources,
            metadata=metadata,
        )
        tasks.append(task)
        secrets[task_id] = {
            "gold_files": dict(gold.get("gold_files") or {}),
            "gold_command": str(gold.get("gold_command") or ""),
            "verifier_files": {},
            "source_dir": str(task_dir),
            "tests_dir": str(verifier_spec.get("build_context") or ""),
        }

    if not tasks:
        raise ValueError("no terminal-bench tasks supplied")
    suite_license, license_source = _resolve_suite_license(license, task_licenses)
    bmv_id = _version_id_for(benchmark_id, version, [(task, secrets[task.task_id]) for task in tasks])
    for task in tasks:
        task.benchmark_version_id = bmv_id
    benchmark = Benchmark(
        benchmark_id=benchmark_id,
        project_id=project_id,
        name=name,
        version=version,
        source="terminal-bench",
        license=suite_license,
        description="Terminal-Bench task subset (artifact mode, separate verifier).",
    )
    store.save_benchmark(benchmark)
    version_obj = BenchmarkVersion(
        benchmark_version_id=bmv_id,
        benchmark_id=benchmark_id,
        version=version,
        digest="",
        verifier_mode=_derive_verifier_mode(tasks),
        tasks=tasks,
        requirements={
            "cpus": max(float(t.resources.get("cpus") or 1.0) for t in tasks),
            "memory_mb": max(int(t.resources.get("memory_mb") or 1024) for t in tasks),
            "network": any(bool(t.environment.get("network")) for t in tasks),
        },
        provenance={
            "source": "terminal-bench",
            "license": suite_license,
            "license_source": license_source,
            "task_licenses": dict(sorted(task_licenses.items())),
            "separate_verifier": True,
            "loader": "evalops.tasks.terminal_bench.load_terminal_bench",
            "image_policy": {
                "cache": image_cache,
                "visibility": image_visibility,
                "namespace": image_namespace,
                "pushed": False,
            },
        },
        health="unknown",
    )
    store.save_benchmark_version(version_obj, secrets)
    _notify(
        {
            "phase": "persist",
            "current": total,
            "total": total,
            "images_done": total * 2 if build_images else 0,
            "images_total": total * 2 if build_images else 0,
            "message": "benchmark version saved",
        }
    )
    return version_obj
