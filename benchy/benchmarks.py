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
from typing import Any, Optional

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


def register_local_suite(
    store: Store,
    project_id: str,
    path: str | Path,
    *,
    name: str = "",
    license: str = "internal",
    verifier_mode: str = "patch",
    version: str = "1.0.0",
) -> BenchmarkVersion:
    """Register a custom local suite from a directory or a suite JSON file.

    Accepted forms:
    - a directory containing ``suite.json``;
    - a ``suite.json`` file;
    - a directory of ``*.json`` task files.
    """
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
        verifier_mode=verifier_mode,
        tasks=[t for t, _ in task_specs],
        requirements=suite.get("requirements", {}),
        provenance={"source": f"local:{root}", "license": license},
        health="unknown",
    )
    store.save_benchmark_version(version_obj, {t.task_id: s for t, s in task_specs})
    return version_obj


def register_terminal_bench(
    store: Store,
    project_id: str,
    task_dirs: list[str | Path],
    *,
    name: str = "terminal-bench-custom",
    version: str = "2.x",
) -> BenchmarkVersion:
    """Best-effort loader for Terminal-Bench task directories.

    Terminal-Bench 2.x tasks contain ``task.yaml`` (instruction), a Dockerfile,
    and a separate verifier under ``tests/``. This loader is intentionally
    conservative: it records the task material and marks health ``unknown``
    until the health gates run. It never invents a verifier.
    """
    import re

    bmv_id = f"bmkv_{sha256_json({'tasks': [str(p) for p in task_dirs], 'version': version})[:12]}"
    benchmark_id = f"bmk_{sha256_json({'name': name})[:12]}"
    tasks: list[TaskDef] = []
    secrets: dict[str, dict[str, Any]] = {}
    for raw in task_dirs:
        task_dir = Path(raw).expanduser().resolve()
        if not task_dir.exists():
            raise FileNotFoundError(f"task directory not found: {task_dir}")
        task_id = task_dir.name
        instruction = ""
        for candidate in ("task.yaml", "task.yml", "instruction.md", "README.md"):
            path = task_dir / candidate
            if path.exists():
                text = path.read_text(encoding="utf-8", errors="replace")
                match = re.search(r"(?ms)^instruction:\s*[|>]?\s*\n?(.*)$", text)
                instruction = (match.group(1).strip() if match else text.strip())[:8000]
                break
        dockerfile = task_dir / "Dockerfile"
        base_image = "python:3.12-slim"
        if dockerfile.exists():
            for line in dockerfile.read_text(errors="replace").splitlines():
                if line.upper().startswith("FROM "):
                    base_image = line.split(None, 1)[1].strip()
                    break
        verification = {
            "mode": "artifact",
            "copy_paths": ["/app"],
            "command": "bash test.sh",
            "timeout_s": 300,
        }
        verifier_files: dict[str, str] = {}
        tests_dir = task_dir / "tests"
        if tests_dir.is_dir():
            for file in tests_dir.rglob("*"):
                if file.is_file() and file.name in {"test.sh", "run-tests.sh"}:
                    verifier_files[file.name] = file.read_text(errors="replace")
        task = TaskDef(
            task_id=task_id,
            benchmark_version_id=bmv_id,
            instruction=instruction or f"Complete the task in {task_id}.",
            environment={
                "base_image": base_image,
                "workdir": "/app",
                "files": {},
                "setup": [],
                "network": False,
            },
            verification=verification,
            resources={"cpus": 2.0, "memory_mb": 4096, "disk_mb": 10240, "gpus": 0},
            metadata={"category": "terminal-bench", "source": str(task_dir), "health": "unknown"},
        )
        tasks.append(task)
        secrets[task_id] = {"verifier_files": verifier_files, "source_dir": str(task_dir)}
    if not tasks:
        raise ValueError("no terminal-bench tasks supplied")
    benchmark = Benchmark(
        benchmark_id=benchmark_id,
        project_id=project_id,
        name=name,
        version=version,
        source="terminal-bench",
        license="check-benchmark-license",
        description="Terminal-Bench task subset (artifact mode, separate verifier).",
    )
    store.save_benchmark(benchmark)
    version_obj = BenchmarkVersion(
        benchmark_version_id=bmv_id,
        benchmark_id=benchmark_id,
        version=version,
        digest="",
        verifier_mode="artifact",
        tasks=tasks,
        requirements={"cpus": 2, "memory_mb": 4096, "network": False},
        provenance={"source": "terminal-bench", "license": "check-benchmark-license"},
        health="unknown",
    )
    store.save_benchmark_version(version_obj, secrets)
    return version_obj
