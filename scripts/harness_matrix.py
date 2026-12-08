#!/usr/bin/env python3
"""Run the real harness E2E matrix with bounded time and honest outcomes.

The matrix proves that the derived-harness-image seam works for real harnesses,
not just for injected unit-test callables. Each cell:

1. registers a frozen harness manifest with an exact install pin;
2. runs one real benchmark task in Docker through the per-trial gateway;
3. requires a scored ``PASS`` (not a simulated verdict);
4. requires a verified evidence bundle;
5. asserts that the harness was preinstalled in a derived image and that no
   installer ran during the trial.

The deterministic fixture model is deliberate: this matrix measures integration,
not frontier-model quality. It needs no provider credentials and no mutable
``latest`` install. A missing Docker daemon or base image is reported as
``skipped`` with a reason; it is never reported as a pass.

Usage::

    python scripts/harness_matrix.py plan --json
    python scripts/harness_matrix.py run --json --require-pass
    python scripts/harness_matrix.py run --cell mini-swe-agent-no-git
    python scripts/harness_matrix.py register --home ~/.benchy --json

``register`` freezes the ladder harness profile (``ladder_cells()``) without
running anything. The smoke cells stay at ``max_steps=4``; a real-model ladder
trial needs a budget that can cover the harness prompt's own workflow, so it
uses the registered ladder manifest instead of the smoke cell.

Exit codes for ``run``: 0 all attempted cells passed (or none were selected),
1 at least one cell failed, 2 ``--require-pass`` was requested and no real pass
was produced, including the all-skipped case.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

REPO_ROOT = Path(__file__).resolve().parents[1]
# Running as a file puts ``scripts/`` on sys.path, not the worktree root. Make
# the checkout under test authoritative even when a global editable install
# points at another checkout.
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
FIXTURE_ROOT = REPO_ROOT / "benchy" / "fixtures" / "harness_matrix"
SUITE_PATH = FIXTURE_ROOT / "suite.json"
SCHEMA_VERSION = 1
DEFAULT_CELL_TIMEOUT_S = 900
DEFAULT_TRIAL_TIMEOUT_S = 300
DEFAULT_MAX_WALL_CLOCK_S = 1800


def matrix_suite_version(path: Path = SUITE_PATH) -> str:
    """Version the matrix registers for its local suite.

    ``register_local_suite`` derives the benchmark-version id from the suite
    path and this version only, so the version has to move whenever the task
    bytes move; otherwise a content change rewrites the previous ``bmkv_`` row
    in place instead of adding a new benchmark version.

    A missing, blank, padded or non-string ``version`` raises instead of
    falling back to a default: a fallback would resolve to the previous
    version's ``bmkv_`` row and silently rewrite it with the new task bytes —
    the exact in-place rewrite that bumping the version exists to prevent.
    """
    suite = json.loads(path.read_text(encoding="utf-8"))
    version = suite.get("version")
    if not isinstance(version, str) or not version.strip():
        raise ValueError(f"suite file has no usable 'version' key: {path}")
    if version != version.strip():
        raise ValueError(
            f"suite version has surrounding whitespace: {version!r} in {path}"
        )
    return version


@dataclass(frozen=True)
class Cell:
    """One harness x benchmark x image combination."""

    id: str
    harness: str
    version: str
    task_id: str
    base_image: str
    install: dict[str, Any]
    entrypoint: dict[str, Any]
    source_commit: str
    source_url: str
    capabilities: dict[str, Any]
    headless: dict[str, Any]
    metadata: dict[str, Any]
    assertions: dict[str, Any] = field(default_factory=dict)
    notes: str = ""
    # Optional explicit store id. The matrix smoke cells derive
    # ``harn_matrix_<cell id>``; a capability-measurement profile declares its
    # own id so a run records which budget produced its number.
    harness_id: str = ""

    def record_id(self) -> str:
        return self.harness_id or f"harn_matrix_{_slug(self.id)}"

    def manifest(self) -> dict[str, Any]:
        return {
            "name": self.harness,
            "version": self.version,
            "source": {
                "repo_url": self.source_url,
                "commit": self.source_commit,
                "subdir": ".",
            },
            "install": dict(self.install),
            "entrypoint": dict(self.entrypoint),
            "capabilities": dict(self.capabilities),
            "headless": dict(self.headless),
            "metadata": dict(self.metadata),
        }

    def install_command(self) -> str:
        return str(self.install.get("command") or "")

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "harness": self.harness,
            "version": self.version,
            "task_id": self.task_id,
            "base_image": self.base_image,
            "install": dict(self.install),
            "entrypoint": dict(self.entrypoint),
            "capabilities": dict(self.capabilities),
            "assertions": dict(self.assertions),
            "notes": self.notes,
        }


def _mini_cell() -> Cell:
    version = "2.4.6"
    return Cell(
        id="mini-swe-agent-no-git",
        harness="mini-swe-agent",
        version=version,
        task_id="matrix-mini-greeting",
        base_image="python:3.12-slim",
        source_url="https://github.com/SWE-agent/mini-swe-agent",
        source_commit="b" * 40,
        install={
            "kind": "pip",
            "command": (
                f"SETUPTOOLS_SCM_PRETEND_VERSION={version} python -m pip install "
                "--quiet --no-cache-dir --break-system-packages ."
            ),
            "workdir": "/opt/benchy-harness",
            "timeout_s": 900,
        },
        entrypoint={
            "command_template": (
                "mini -c mini.yaml -c agent.step_limit={max_steps} "
                "-t {instruction} -m openai/{model} -y --exit-immediately"
            ),
            "workdir": "/workspace",
            "timeout_s": 300,
            "env": {
                "OPENAI_API_BASE": "{base_url}",
                "OPENAI_API_KEY": "{api_key}",
                "MSWEA_CONFIGURED": "true",
                "MSWEA_COST_TRACKING": "ignore_errors",
                "MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT": "2",
            },
        },
        capabilities={"timeout_s": 300, "max_steps": 4},
        headless={
            "stdin": "closed",
            "tty": False,
            "non_interactive_flags": ["-y", "--exit-immediately"],
            "exit_after_run": True,
        },
        metadata={
            "harness_family": "mini-swe-agent",
            "install_pin": {
                "kind": "source-commit",
                "version": version,
                "source_commit": "b" * 40,
            },
        },
        assertions={"derived_image": True, "base_has_git": False, "derived_has_git": False},
        notes=(
            "Source pin resolves to the exact PyPI release plus mcp; the base "
            "image has no git, so this proves the derived-image path."
        ),
    )


def _aider_cell() -> Cell:
    version = "0.86.2"
    return Cell(
        id="aider-git-tag-install",
        harness="aider",
        version=version,
        task_id="matrix-aider-greeting",
        base_image="python:3.11",
        source_url="https://github.com/Aider-AI/aider",
        source_commit="d" * 40,
        install={
            "kind": "pip",
            "command": (
                "python -m pip install --quiet --no-cache-dir "
                f"--break-system-packages aider-chat=={version}"
            ),
            "workdir": "/opt/benchy-harness",
            "timeout_s": 900,
        },
        entrypoint={
            "command_template": (
                "aider --message {instruction} --yes --no-auto-commits "
                "--no-check-update --no-stream --edit-format whole "
                "--model openai/{model} --openai-api-base {base_url} "
                "--openai-api-key {api_key}"
            ),
            "workdir": "/workspace",
            "timeout_s": 300,
            "env": {
                "OPENAI_API_BASE": "{base_url}",
                "OPENAI_API_KEY": "{api_key}",
                "AIDER_MODEL": "openai/{model}",
            },
        },
        capabilities={"timeout_s": 300, "max_steps": 4},
        headless={
            "stdin": "closed",
            "tty": False,
            "non_interactive_flags": [
                "--yes",
                "--no-auto-commits",
                "--no-check-update",
                "--no-stream",
                "--edit-format",
                "whole",
            ],
            "exit_after_run": True,
        },
        metadata={
            "harness_family": "aider",
            "install_pin": {
                "kind": "exact-package",
                "package": "aider-chat",
                "version": version,
            },
        },
        assertions={"derived_image": True, "base_has_git": True, "derived_has_git": True},
        notes=(
            "Installs the exact aider-chat release (tag/release artifact), not "
            "a mutable latest. The image includes git because Aider expects a "
            "normal repository."
        ),
    )


def _opencode_cell() -> Cell:
    version = "1.19.5"
    # The provider config must stay model-agnostic: the executor substitutes
    # {model}/{base_url}/{api_key} per trial from the run's selected model, so a
    # real ``--model`` ref (e.g. nvidia/nemotron-3-ultra-550b-a55b) resolves
    # instead of failing in opencode before the first gateway call. The nightly
    # matrix still passes ``fixture-model``, which renders the same config this
    # cell has always used.
    config = {
        "$schema": "https://opencode.ai/config.json",
        "model": "benchy/{model}",
        "provider": {
            "benchy": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "Benchy",
                "options": {
                    "baseURL": "{base_url}",
                    "apiKey": "{api_key}",
                },
                "models": {
                    "{model}": {
                        "name": "{model}",
                        "tool_call": True,
                    }
                },
            }
        },
        "autoupdate": False,
        "share": "disabled",
    }
    return Cell(
        id="opencode-npm-pin",
        harness="opencode",
        version=version,
        task_id="matrix-opencode-greeting",
        base_image="node:22-slim",
        source_url="https://github.com/sst/opencode",
        source_commit="e" * 40,
        install={
            "kind": "command",
            # opencode-ai's optionalDependencies can select musl variants on a
            # glibc image. Installing the platform binary explicitly is the
            # documented remediation and keeps the version pinned.
            "command": (
                "npm install -g --no-fund --no-audit "
                f"opencode-ai@{version} opencode-linux-x64@{version}"
            ),
            "workdir": "/opt/benchy-harness",
            "timeout_s": 900,
        },
        entrypoint={
            "command_template": (
                "opencode run --model benchy/{model} --auto {instruction}"
            ),
            "workdir": "/workspace",
            "timeout_s": 300,
            "env": {
                "OPENAI_API_BASE": "{base_url}",
                "OPENAI_API_KEY": "{api_key}",
                "OPENCODE_CONFIG_CONTENT": json.dumps(config, separators=(",", ":")),
                "OPENCODE_DISABLE_AUTOUPDATE": "true",
                "OPENCODE_DISABLE_DEFAULT_PLUGINS": "true",
                "OPENCODE_DISABLE_LSP_DOWNLOAD": "true",
            },
        },
        capabilities={"timeout_s": 300, "max_steps": 4},
        headless={
            "stdin": "closed",
            "tty": False,
            "non_interactive_flags": ["run", "--auto"],
            "exit_after_run": True,
        },
        metadata={
            "harness_family": "opencode",
            "install_pin": {
                "kind": "exact-package",
                "package": "opencode-ai",
                "version": version,
            },
        },
        assertions={"derived_image": True, "base_has_git": False, "derived_has_git": False},
        notes=(
            "Exact npm pin of opencode-ai plus the platform binary package. "
            "Provider configuration comes from OPENCODE_CONFIG_CONTENT so no "
            "home-directory state is read."
        ),
    )


def _ladder_mini_cell() -> Cell:
    """The capability budget the north-star ladder measures with.

    ``_mini_cell()`` is the matrix smoke cell: it exists to prove the derived
    image seam works, with a deterministic fixture model, and it is deliberately
    cheap (``max_steps=4``). Reusing it for a real-model ladder trial is a
    measurement bug: mini-swe-agent 2.4.6's own ``mini.yaml`` prompt prescribes
    a six-step workflow ("analyze, reproduce, edit, verify, edge cases,
    submit"), so a four-step ceiling kills an agent that follows the
    instructions before it can edit anything. The trial then scores
    ``MODEL_FAIL`` for a harness budget, not for model output.

    This profile keeps the exact same pinned install, entrypoint and image
    assertions as the smoke cell and changes only the agent budget: enough
    steps to cover the prompt's own workflow with room to explore, and a trial
    timeout that a 20-step run fits inside. It is registered by ``register``,
    never run by the smoke matrix.
    """
    smoke = _mini_cell()
    return replace(
        smoke,
        id="ladder-mini-swe-agent",
        harness_id="harn_ladder_mini-swe-agent-2.4.6",
        entrypoint={**smoke.entrypoint, "timeout_s": 900},
        capabilities={"timeout_s": 900, "max_steps": 20},
        notes=(
            "North-star ladder budget for mini-swe-agent 2.4.6: max_steps=20, "
            "timeout_s=900. Same source pin, entrypoint and derived-image "
            "assertions as the matrix smoke cell; only the agent budget "
            "differs, because the smoke cell's 4-step cap is below the "
            "prompt's own 6-step workflow and cannot measure capability."
        ),
    )


def cells() -> list[Cell]:
    """The matrix definition. Ordered cheapest/no-git first.

    These are smoke cells: they run with the deterministic fixture model and
    must stay cheap. Capability measurements use ``ladder_cells()``.
    """
    return [_mini_cell(), _aider_cell(), _opencode_cell()]


def ladder_cells() -> list[Cell]:
    """Harness profiles frozen for real-model north-star ladder trials."""
    return [_ladder_mini_cell()]


def select_cells(all_cells: Iterable[Cell], requested: Iterable[str]) -> list[Cell]:
    wanted = [str(item).strip() for item in requested if str(item).strip()]
    if not wanted:
        return list(all_cells)
    by_id = {cell.id: cell for cell in all_cells}
    unknown = [item for item in wanted if item not in by_id]
    if unknown:
        raise SystemExit(f"unknown matrix cell(s): {', '.join(unknown)}")
    return [by_id[item] for item in wanted]


# -- environment checks ------------------------------------------------------


def docker_version(timeout_s: int = 10) -> str:
    if shutil.which("docker") is None:
        return ""
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip() if proc.returncode == 0 else ""


def _docker(*args: str, timeout_s: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args],
        capture_output=True,
        text=True,
        timeout=timeout_s,
        check=False,
    )


def local_image(image: str) -> bool:
    try:
        return _docker("image", "inspect", image, timeout_s=30).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def ensure_base_image(image: str, *, timeout_s: int = 600) -> tuple[bool, str]:
    """Pull a base image when absent. Returns ``(available, reason)``."""
    if local_image(image):
        return True, ""
    try:
        proc = _docker("pull", image, timeout_s=timeout_s)
    except subprocess.TimeoutExpired:
        return False, f"docker pull {image} exceeded {timeout_s}s"
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"docker pull {image} failed: {exc}"
    if proc.returncode != 0:
        detail = ((proc.stderr or "") + (proc.stdout or "")).strip()[-800:]
        return False, f"docker pull {image} failed: {detail}"
    return True, ""


def base_image_has_git(image: str, *, timeout_s: int = 120) -> Optional[bool]:
    try:
        proc = _docker(
            "run",
            "--rm",
            "--network",
            "none",
            "--entrypoint",
            "sh",
            image,
            "-lc",
            "command -v git >/dev/null 2>&1 && echo yes || echo no",
            timeout_s=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip().endswith("yes")


# -- pure result contract ----------------------------------------------------


def _event_kinds(events: Iterable[Mapping[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for event in events:
        kind = str(event.get("kind") or "")
        data = event.get("data")
        grouped.setdefault(kind, []).append(dict(data) if isinstance(data, Mapping) else {})
    return grouped


def evaluate_cell(
    *,
    run_status: str,
    trials: list[Mapping[str, Any]],
    bundle: Mapping[str, Any],
    events: Iterable[Mapping[str, Any]],
    assertions: Mapping[str, Any],
    base_has_git: Optional[bool],
    derived_has_git: Optional[bool] = None,
) -> tuple[str, str]:
    """Classify one finished cell. A pass needs a real verdict *and* evidence.

    This is deliberately strict: a green run with an unverified bundle is a
    failure of the matrix contract, not a pass.
    """
    if str(run_status).upper() != "COMPLETED":
        return "fail", f"run finished with status {run_status}"
    if not trials:
        return "fail", "run produced no trials"
    trial = trials[0]
    if bool(trial.get("excluded")):
        return "fail", (
            "trial was excluded: "
            f"{trial.get('failure_class') or 'UNKNOWN'}: {trial.get('exclude_reason') or ''}".strip()
        )
    verdict = str(trial.get("verdict") or "").upper()
    if verdict != "PASS":
        verification = trial.get("verification") or {}
        detail = ""
        repeats = verification.get("repeats") if isinstance(verification, Mapping) else None
        if isinstance(repeats, list) and repeats:
            detail = str((repeats[0] or {}).get("output") or "")[-500:]
        return "fail", (
            f"trial verdict is {verdict or 'missing'} "
            f"({trial.get('failure_class') or 'UNKNOWN'})"
            + (f": {detail}" if detail else "")
        )

    path = str(bundle.get("path") or "")
    if not path:
        return "fail", "run has no evidence bundle path"
    if not bool(bundle.get("verified")):
        return "fail", f"evidence bundle is not verified: {path}"

    grouped = _event_kinds(events)
    if "harness.install_fallback" in grouped:
        return "fail", "harness was installed at trial time (install_fallback event)"
    if bool(assertions.get("derived_image", True)):
        installed = grouped.get("harness.preinstalled") or []
        if not installed:
            return "fail", "no harness.preinstalled event: the derived image path was not used"
        image = str((installed[0] or {}).get("image") or "")
        if not image.startswith("benchy-harness-"):
            return "fail", f"preinstalled harness image is not content-addressed: {image!r}"

    expected_git = assertions.get("base_has_git")
    if expected_git is not None:
        if base_has_git is None:
            return "fail", "could not determine whether the base image contains git"
        if bool(expected_git) != bool(base_has_git):
            return "fail", (
                f"base image git expectation failed: expected {expected_git}, got {base_has_git}"
            )
    expected_derived_git = assertions.get("derived_has_git")
    if expected_derived_git is not None:
        if derived_has_git is None:
            return "fail", "could not determine whether the derived image contains git"
        if bool(expected_derived_git) != bool(derived_has_git):
            return "fail", (
                "derived image git expectation failed: expected "
                f"{expected_derived_git}, got {derived_has_git}"
            )
    return "pass", "real PASS with a verified evidence bundle"


# -- runner ------------------------------------------------------------------


def _slug(text: str) -> str:
    cleaned = "".join(ch if ch.isalnum() or ch in "._-" else "-" for ch in text.lower())
    return cleaned.strip("-.")[:48] or "cell"


def _wall_clock_guard(started: float, max_wall_clock_s: int) -> Optional[str]:
    if max_wall_clock_s <= 0:
        return None
    elapsed = time.time() - started
    if elapsed >= max_wall_clock_s:
        return (
            f"matrix wall-clock budget exhausted ({elapsed:.0f}s >= "
            f"{max_wall_clock_s}s); cell not started"
        )
    return None


def _write_json(payload: Mapping[str, Any], path: Optional[str]) -> None:
    if not path:
        return
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _result_cell(
    cell: Cell,
    *,
    status: str,
    reason: str,
    base_has_git: Optional[bool] = None,
) -> dict[str, Any]:
    return {
        "id": cell.id,
        "harness": cell.harness,
        "version": cell.version,
        "task_id": cell.task_id,
        "base_image": cell.base_image,
        "install_command": cell.install_command(),
        "entrypoint_template": str(cell.entrypoint.get("command_template") or ""),
        "status": status,
        "reason": reason,
        "base_has_git": base_has_git,
        "derived_has_git": None,
        "run_id": "",
        "bundle": {},
        "harness_image": {},
        "trial": {},
        "duration_s": 0.0,
    }


def plan_matrix(
    all_cells: list[Cell],
    *,
    docker_ok: bool,
    docker_reason: str = "",
) -> dict[str, Any]:
    planned: list[dict[str, Any]] = []
    for cell in all_cells:
        if not docker_ok:
            planned.append(
                _result_cell(
                    cell,
                    status="skipped",
                    reason=docker_reason or "docker daemon is not available",
                )
            )
            continue
        status = "ready"
        reason = ""
        if not local_image(cell.base_image):
            reason = f"base image {cell.base_image} is not local; run will pull it"
        planned.append(_result_cell(cell, status=status, reason=reason))
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "benchy.harness-matrix.plan",
        "generated_at": time.time(),
        "docker": {"available": docker_ok, "reason": docker_reason},
        "cells": planned,
        "summary": {
            "total": len(planned),
            "ready": sum(1 for item in planned if item["status"] == "ready"),
            "skipped": sum(1 for item in planned if item["status"] == "skipped"),
        },
    }


def register_cells(
    all_cells: list[Cell],
    *,
    home: Path,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Freeze the selected cells' manifests in the store without running a task.

    This is the ladder's registration path. It writes each manifest exactly as
    declared; the matrix runner instead clamps ``timeout_s`` to its own trial
    bound, so a smoke run cannot be used to freeze a longer ladder timeout.

    A record that already exists with the same content hash is left alone and
    reported as ``unchanged``. A record whose content hash differs is a hard
    refusal: replacing a frozen manifest in place would silently re-label every
    earlier measurement made with it.
    """
    from benchy.config import Settings
    from benchy.context import AppContext
    from benchy.domain import HarnessRecord, SourceRepo
    from benchy.errors import NotFound
    from benchy.hashing import sha256_json
    from benchy.states import ManifestStatus

    say = progress or (lambda _message: None)
    home.mkdir(parents=True, exist_ok=True)
    settings = Settings.load(home)
    settings.runtime = "docker"
    context = AppContext.create(settings, runtime="docker", start_worker=False)
    results: list[dict[str, Any]] = []
    try:
        for cell in all_cells:
            manifest = cell.manifest()
            content_hash = sha256_json(manifest)
            harness_id = cell.record_id()
            try:
                existing = context.store.get_harness(harness_id)
            except NotFound:
                existing = None
            if existing is not None and existing.content_hash != content_hash:
                raise SystemExit(
                    f"refusing to replace frozen harness {harness_id}: stored content "
                    f"hash {existing.content_hash} != declared {content_hash}; declare "
                    "a new cell id instead of mutating a frozen manifest"
                )
            if existing is None:
                source_id = f"src_matrix_{_slug(cell.id)}"
                context.store.save_source(
                    SourceRepo(
                        source_id=source_id,
                        project_id=context.project.project_id,
                        repo_url=cell.source_url,
                        commit=cell.source_commit,
                    )
                )
                context.store.save_harness(
                    HarnessRecord(
                        manifest_id=harness_id,
                        project_id=context.project.project_id,
                        source_id=source_id,
                        status=ManifestStatus.FROZEN,
                        name=cell.harness,
                        version=cell.version,
                        content_hash=content_hash,
                        manifest=manifest,
                        confidence=1.0,
                        engine="docker",
                    )
                )
                status = "created"
            else:
                status = "unchanged"
            results.append(
                {
                    "id": cell.id,
                    "harness_id": harness_id,
                    "name": cell.harness,
                    "version": cell.version,
                    "status": status,
                    "content_hash": content_hash,
                    "capabilities": dict(cell.capabilities),
                }
            )
            say(f"{status.upper():9} {harness_id} ({cell.harness} {cell.version})")
    finally:
        context.close()
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "benchy.harness-matrix.register",
        "generated_at": time.time(),
        "home": str(home),
        "cells": results,
    }


def run_matrix(
    all_cells: list[Cell],
    *,
    home: Path,
    cell_timeout_s: int = DEFAULT_CELL_TIMEOUT_S,
    trial_timeout_s: int = DEFAULT_TRIAL_TIMEOUT_S,
    max_wall_clock_s: int = DEFAULT_MAX_WALL_CLOCK_S,
    progress: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Run selected cells. Every cell is bounded by its own timeout."""
    started = time.time()
    say = progress or (lambda _message: None)
    version = docker_version()
    if not version:
        reason = "docker daemon is not available; live E2E cells were not run"
        return {
            "schema_version": SCHEMA_VERSION,
            "kind": "benchy.harness-matrix.run",
            "generated_at": time.time(),
            "invocation": f"matrix-{int(started)}-{os.getpid()}",
            "home": str(home),
            "docker": {"available": False, "version": "", "reason": reason},
            "cells": [
                _result_cell(cell, status="skipped", reason=reason) for cell in all_cells
            ],
            "summary": {
                "total": len(all_cells),
                "pass": 0,
                "fail": 0,
                "skipped": len(all_cells),
                "verified_bundles": 0,
                "real_passes": 0,
            },
        }

    # Import after the caller has selected a state directory. The offline test
    # suite imports this module without touching a real store.
    from benchy.benchmarks import register_local_suite
    from benchy.config import Settings
    from benchy.context import AppContext
    from benchy.demo import wait_for_run
    from benchy.domain import HarnessRecord, SourceRepo
    from benchy.hashing import sha256_json
    from benchy.states import ManifestStatus

    home.mkdir(parents=True, exist_ok=True)
    settings = Settings.load(home)
    settings.runtime = "docker"
    context = AppContext.create(settings, runtime="docker", start_worker=False)
    invocation = f"matrix-{int(started)}-{os.getpid()}"
    results: list[dict[str, Any]] = []
    try:
        bmv = register_local_suite(
            context.store,
            context.project.project_id,
            SUITE_PATH,
            name="harness-matrix",
            version=matrix_suite_version(),
        )
        task_ids = {task.task_id for task in bmv.tasks}
        for cell in all_cells:
            blocked = _wall_clock_guard(started, max_wall_clock_s)
            if blocked:
                say(f"SKIP {cell.id}: {blocked}")
                results.append(_result_cell(cell, status="skipped", reason=blocked))
                continue
            if cell.task_id not in task_ids:
                reason = f"fixture task {cell.task_id} is not in {SUITE_PATH}"
                say(f"FAIL {cell.id}: {reason}")
                results.append(_result_cell(cell, status="fail", reason=reason))
                continue

            available, reason = ensure_base_image(cell.base_image)
            if not available:
                say(f"SKIP {cell.id}: {reason}")
                results.append(_result_cell(cell, status="skipped", reason=reason))
                continue
            git_present = base_image_has_git(cell.base_image)

            say(f"RUN  {cell.id} ({cell.harness} {cell.version} on {cell.base_image})")
            cell_started = time.time()
            manifest = cell.manifest()
            # The runner's trial bound is authoritative for this matrix run.
            # The executor still clamps it by the run budget and hard ceiling.
            manifest.setdefault("capabilities", {})["timeout_s"] = int(trial_timeout_s)
            manifest.setdefault("entrypoint", {})["timeout_s"] = int(trial_timeout_s)
            source_id = f"src_matrix_{_slug(cell.id)}"
            harness_id = cell.record_id()
            context.store.save_source(
                SourceRepo(
                    source_id=source_id,
                    project_id=context.project.project_id,
                    repo_url=cell.source_url,
                    commit=cell.source_commit,
                )
            )
            record = HarnessRecord(
                manifest_id=harness_id,
                project_id=context.project.project_id,
                source_id=source_id,
                status=ManifestStatus.FROZEN,
                name=cell.harness,
                version=cell.version,
                content_hash=sha256_json(manifest),
                manifest=manifest,
                confidence=1.0,
                engine="docker",
            )
            context.store.save_harness(record)

            run = context.runs.create(
                project_id=context.project.project_id,
                harness_manifest_id=harness_id,
                arms=[
                    {
                        "benchmark_version_id": bmv.benchmark_version_id,
                        "model_ids": ["fixture-model"],
                    }
                ],
                benchmark_version_id=bmv.benchmark_version_id,
                task_ids=[cell.task_id],
                trials_per_task=1,
                budget={
                    "max_usd": 5.0,
                    "max_prompt_tokens": 200_000,
                    "max_completion_tokens": 20_000,
                    "max_wall_clock_s": max(60, min(cell_timeout_s, 900)),
                    "trial_timeout_s": int(trial_timeout_s),
                },
                concurrency={"max_trials": 1, "max_per_node": 1},
                retries={"max_infra": 0, "max_verifier": 0},
                verification={"repeats": 2},
                metadata={
                    "matrix": True,
                    "cell_id": cell.id,
                    "invocation": invocation,
                },
                idempotency_key=f"{invocation}-{cell.id}",
            )
            context.runs.plan(run.run_id)
            context.runs.start(run.run_id, reason=f"harness matrix: {cell.id}")
            run = wait_for_run(context, run.run_id, timeout_s=cell_timeout_s)
            if run.status.value not in {"COMPLETED", "FAILED", "CANCELLED"}:
                try:
                    context.runs.cancel(
                        run.run_id,
                        reason=f"matrix cell exceeded {cell_timeout_s}s",
                    )
                except Exception:  # noqa: BLE001 - timeout is already the result
                    pass
                run = context.store.get_run(run.run_id)

            trials = [trial.to_dict() for trial in context.store.list_trials(run.run_id)]
            bundle = dict((run.recovery or {}).get("bundle") or {})
            if bundle.get("path") and not bundle.get("verified"):
                try:
                    verification = context.evidence.verify_bundle(bundle["path"])
                    bundle["verified"] = bool(verification.ok)
                    bundle["errors"] = list(verification.errors)
                except Exception as exc:  # noqa: BLE001 - report, do not fake a pass
                    bundle["verified"] = False
                    bundle["errors"] = [str(exc)]
            events = [
                {"kind": event.kind, "data": event.data}
                for event in context.store.list_events(run.run_id)
            ]
            grouped = _event_kinds(events)
            installed = (grouped.get("harness.preinstalled") or [{}])[0]
            derived_image = str(installed.get("image") or "")
            derived_git = (
                base_image_has_git(derived_image) if derived_image else None
            )
            status, outcome = evaluate_cell(
                run_status=run.status.value,
                trials=trials,
                bundle=bundle,
                events=events,
                assertions=cell.assertions,
                base_has_git=git_present,
                derived_has_git=derived_git,
            )
            cell_result = _result_cell(
                cell, status=status, reason=outcome, base_has_git=git_present
            )
            cell_result.update(
                {
                    "derived_has_git": derived_git,
                    "run_id": run.run_id,
                    "bundle": {
                        "path": bundle.get("path", ""),
                        "digest": bundle.get("digest", ""),
                        "verified": bool(bundle.get("verified")),
                        "errors": list(bundle.get("errors") or []),
                    },
                    "harness_image": {
                        "tag": installed.get("image", ""),
                        "base_image": installed.get("base_image", ""),
                        "cache_hit": bool(installed.get("cache_hit")),
                        "install": dict(installed.get("install") or {}),
                    },
                    "trial": {
                        "trial_id": (trials[0].get("trial_id") if trials else ""),
                        "state": (trials[0].get("state") if trials else ""),
                        "verdict": (trials[0].get("verdict") if trials else ""),
                        "failure_class": (
                            trials[0].get("failure_class") if trials else ""
                        ),
                        "excluded": bool(trials[0].get("excluded")) if trials else True,
                        "evidence": dict((trials[0].get("evidence") or {})) if trials else {},
                    },
                    "duration_s": round(time.time() - cell_started, 2),
                }
            )
            results.append(cell_result)
            say(f"{status.upper():4} {cell.id}: {outcome}")
    finally:
        context.close()

    summary = {
        "total": len(results),
        "pass": sum(1 for item in results if item["status"] == "pass"),
        "fail": sum(1 for item in results if item["status"] == "fail"),
        "skipped": sum(1 for item in results if item["status"] == "skipped"),
        "verified_bundles": sum(
            1 for item in results if bool((item.get("bundle") or {}).get("verified"))
        ),
        "real_passes": sum(
            1
            for item in results
            if item["status"] == "pass"
            and bool((item.get("bundle") or {}).get("verified"))
        ),
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "benchy.harness-matrix.run",
        "generated_at": time.time(),
        "invocation": invocation,
        "home": str(home),
        "docker": {"available": True, "version": version, "reason": ""},
        "cells": results,
        "summary": summary,
        "honesty": {
            "pass_rule": (
                "pass requires a non-excluded scored PASS, a verified evidence "
                "bundle, a harness.preinstalled event for a content-addressed "
                "derived image, and no trial-time installer"
            ),
            "live_cells": [cell.id for cell in all_cells],
        },
    }


# -- CLI ---------------------------------------------------------------------


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--cell",
        action="append",
        default=[],
        help="run only this cell id (repeatable)",
    )
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument(
        "--home",
        default=os.environ.get("BENCHY_HOME", ""),
        help="Benchy state directory (default: BENCHY_HOME or ~/.benchy)",
    )
    parser.add_argument("--output", default="", help="also write the JSON result here")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    plan = sub.add_parser("plan", help="show the matrix and skip reasons without running")
    _add_common(plan)
    register = sub.add_parser(
        "register",
        help="freeze the ladder harness manifests in the store (runs nothing)",
    )
    _add_common(register)
    run = sub.add_parser("run", help="run the real Docker E2E cells")
    _add_common(run)
    run.add_argument(
        "--cell-timeout",
        type=int,
        default=DEFAULT_CELL_TIMEOUT_S,
        help="hard wall-clock bound per cell (seconds)",
    )
    run.add_argument(
        "--trial-timeout",
        type=int,
        default=DEFAULT_TRIAL_TIMEOUT_S,
        help="trial timeout advertised to the executor (seconds)",
    )
    run.add_argument(
        "--max-wall-clock",
        type=int,
        default=DEFAULT_MAX_WALL_CLOCK_S,
        help="stop starting new cells after this many seconds",
    )
    run.add_argument(
        "--require-pass",
        action="store_true",
        help="exit 2 when no real PASS was produced (including all-skipped)",
    )
    return parser


def _print_human(payload: Mapping[str, Any]) -> None:
    docker = payload.get("docker") or {}
    print(
        "docker: "
        + (f"ok ({docker.get('version')})" if docker.get("available") else f"unavailable ({docker.get('reason')})")
    )
    for cell in payload.get("cells") or []:
        print(f"{cell['status']:>7}  {cell['id']:<28}  {cell['reason']}")
    summary = payload.get("summary") or {}
    print(
        "summary: "
        f"pass={summary.get('pass', 0)} fail={summary.get('fail', 0)} "
        f"skipped={summary.get('skipped', 0)} verified_bundles={summary.get('verified_bundles', 0)}"
    )


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    home = Path(args.home).expanduser() if args.home else Path.home() / ".benchy"
    if args.command == "register":
        requested = list(args.cell) or [cell.id for cell in ladder_cells()]
        selected = select_cells(cells() + ladder_cells(), requested)
        payload = register_cells(
            selected,
            home=home,
            progress=(lambda message: print(message, file=sys.stderr, flush=True))
            if not args.json
            else None,
        )
        _write_json(payload, args.output)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            for cell in payload["cells"]:
                caps = cell.get("capabilities") or {}
                print(
                    f"{cell['status']:>9}  {cell['harness_id']:<34}  "
                    f"max_steps={caps.get('max_steps')} timeout_s={caps.get('timeout_s')}"
                )
        return 0

    all_cells = select_cells(cells(), args.cell)
    if args.command == "plan":
        version = docker_version()
        docker_ok = bool(version)
        reason = "" if docker_ok else "docker daemon is not available"
        payload = plan_matrix(all_cells, docker_ok=docker_ok, docker_reason=reason)
        payload["docker"]["version"] = version
        payload["home"] = str(home)
        _write_json(payload, args.output)
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            _print_human(payload)
        return 0

    payload = run_matrix(
        all_cells,
        home=home,
        cell_timeout_s=int(args.cell_timeout),
        trial_timeout_s=int(args.trial_timeout),
        max_wall_clock_s=int(args.max_wall_clock),
        progress=(lambda message: print(message, file=sys.stderr, flush=True))
        if not args.json
        else None,
    )
    _write_json(payload, args.output)
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        _print_human(payload)
    summary = payload["summary"]
    if summary["fail"]:
        return 1
    if args.require_pass and not summary["real_passes"]:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
