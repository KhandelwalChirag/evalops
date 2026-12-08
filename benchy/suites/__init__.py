"""Repository suites: versioned manifests under ``benchy/suites``.

A suite is one ``suite.json`` manifest plus relative task files. This module
loads that object and checks its invariants; it does not measure or run it.
Health recording and execution belong to their own services, which reuse the
same manifest instead of inventing a second format.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from benchy.states import FailureClass

SUITES_ROOT = Path(__file__).resolve().parent
MANIFEST_NAME = "suite.json"

SCHEMA_VERSION = 1
HEALTH_STATUSES = ("unmeasured", "healthy", "broken")
RUNTIMES = ("auto", "docker", "process", "simulated")

MANIFEST_KEYS = (
    "schema_version",
    "name",
    "version",
    "description",
    "counted",
    "defaults",
    "tasks",
    "health",
    "excluded",
)
DEFAULT_KEYS = ("repo", "harness", "model", "runtime", "trials", "concurrency", "verify_repeats")
HEALTH_KEYS = ("status", "measured_at", "evidence")
EXCLUDED_KEYS = ("task_id", "class", "reason", "evidence")
EVIDENCE_KEYS = ("path", "sha256")
FAILURE_CLASSES = frozenset(member.value for member in FailureClass)

_HEX64 = re.compile(r"[0-9a-f]{64}")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


class SuiteNotFound(LookupError):
    """The named suite has no readable manifest under the suites root."""


@dataclass(frozen=True)
class Suite:
    """A loaded manifest plus the directory its relative paths resolve in."""

    name: str
    directory: Path
    manifest: dict[str, Any]

    @property
    def manifest_path(self) -> Path:
        return self.directory / MANIFEST_NAME

    @property
    def version(self) -> str:
        return str(self.manifest.get("version") or "")

    @property
    def description(self) -> str:
        return str(self.manifest.get("description") or "")

    @property
    def counted(self) -> int:
        value = self.manifest.get("counted")
        return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0

    @property
    def task_paths(self) -> list[str]:
        tasks = self.manifest.get("tasks")
        return [item for item in tasks if isinstance(item, str)] if isinstance(tasks, list) else []

    def task_definitions(self) -> list[tuple[str, dict[str, Any]]]:
        """Bind each declared path to the task id inside it.

        Unreadable or id-less task files are skipped; ``validate_manifest_file``
        is the place that reports them, so a display path never raises.
        """
        rows: list[tuple[str, dict[str, Any]]] = []
        for raw in self.task_paths:
            try:
                data = json.loads((self.directory / raw).read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(data, dict) and isinstance(data.get("task_id"), str):
                rows.append((data["task_id"], data))
        return rows

    @property
    def task_ids(self) -> list[str]:
        return [task_id for task_id, _ in self.task_definitions()]

    @property
    def health(self) -> dict[str, Any]:
        health = self.manifest.get("health")
        return health if isinstance(health, dict) else {}

    @property
    def excluded(self) -> list[Any]:
        excluded = self.manifest.get("excluded")
        return excluded if isinstance(excluded, list) else []

    def summary(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "version": self.version,
            "description": self.description,
            "path": str(self.manifest_path),
            "counted": self.counted,
            "defaults": self.manifest.get("defaults", {}),
            "task_ids": self.task_ids,
            "health": self.health,
            "excluded": self.excluded,
        }


def _manifest_paths(root: Path) -> dict[str, Path]:
    return {candidate.parent.name: candidate for candidate in sorted(root.glob(f"*/{MANIFEST_NAME}"))}


def load_suite(name: str, root: str | Path | None = None) -> Suite:
    base = Path(root) if root is not None else SUITES_ROOT
    available = _manifest_paths(base)
    key = str(name or "").strip()
    if key not in available:
        listing = ", ".join(sorted(available)) or "none"
        raise SuiteNotFound(f"unknown suite {key!r}; available: {listing}")
    path = available[key]
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise SuiteNotFound(f"{path}: invalid JSON: {exc.msg}") from exc
    if not isinstance(manifest, dict):
        raise SuiteNotFound(f"{path}: top level must be an object")
    return Suite(name=key, directory=path.parent, manifest=manifest)


def list_suites(root: str | Path | None = None) -> list[dict[str, Any]]:
    base = Path(root) if root is not None else SUITES_ROOT
    rows: list[dict[str, Any]] = []
    for name, path in _manifest_paths(base).items():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}
        if not isinstance(manifest, dict):
            manifest = {}
        errors = validate_manifest_file(path)
        tasks = manifest.get("tasks")
        rows.append(
            {
                "name": str(manifest.get("name") or name),
                "version": str(manifest.get("version") or ""),
                "path": str(path),
                "counted": len(tasks) if isinstance(tasks, list) else 0,
                "valid": not errors,
                "errors": errors,
            }
        )
    return rows


def _check_keys(obj: dict[str, Any], allowed: tuple[str, ...], where: str, errors: list[str]) -> None:
    for key in obj:
        if key not in allowed:
            errors.append(f"{where}: unknown key {key!r}")


def _validate_evidence(evidence: Any, suite_root: Path, where: str, errors: list[str]) -> None:
    if not isinstance(evidence, dict):
        errors.append(f"{where}: evidence must be an object with path and sha256")
        return
    _check_keys(evidence, EVIDENCE_KEYS, f"{where}: evidence", errors)
    raw_path = evidence.get("path")
    digest = evidence.get("sha256")
    if not isinstance(raw_path, str) or not raw_path.strip():
        errors.append(f"{where}: evidence.path must be a non-empty relative path")
        return
    relative = PurePosixPath(raw_path)
    if relative.is_absolute() or ".." in relative.parts:
        errors.append(f"{where}: evidence.path {raw_path!r} must stay inside the suite directory")
        return
    target = suite_root / relative
    if not target.is_file():
        errors.append(f"{where}: evidence.path {raw_path!r} does not exist")
        return
    if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
        errors.append(f"{where}: evidence.sha256 must be 64 lowercase hex characters")
        return
    actual = hashlib.sha256(target.read_bytes()).hexdigest()
    if actual != digest:
        errors.append(f"{where}: evidence.path {raw_path!r} sha256 is {actual}, not {digest}")


def validate_manifest_file(manifest_path: str | Path) -> list[str]:
    """Return every invariant violation, specific enough to name the entry."""
    path = Path(manifest_path)
    where = path.name
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return [f"{where}: manifest not found"]
    except json.JSONDecodeError as exc:
        return [f"{where}: invalid JSON at line {exc.lineno}: {exc.msg}"]
    if not isinstance(data, dict):
        return [f"{where}: top level must be an object"]

    errors: list[str] = []
    root = path.parent
    _check_keys(data, MANIFEST_KEYS, where, errors)

    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(f"{where}: schema_version must be {SCHEMA_VERSION}, not {data.get('schema_version')!r}")
    for key in ("name", "version", "description"):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            errors.append(f"{where}: {key} must be a non-empty string")

    defaults = data.get("defaults")
    if not isinstance(defaults, dict):
        errors.append(f"{where}: defaults must be an object")
    else:
        _check_keys(defaults, DEFAULT_KEYS, f"{where}: defaults", errors)
        for key in ("repo", "harness", "model"):
            if not isinstance(defaults.get(key), str) or not defaults.get(key, "").strip():
                errors.append(f"{where}: defaults.{key} must be a non-empty string")
        if defaults.get("runtime") not in RUNTIMES:
            errors.append(f"{where}: defaults.runtime must be one of {', '.join(RUNTIMES)}")
        for key in ("trials", "concurrency", "verify_repeats"):
            value = defaults.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value < 1:
                errors.append(f"{where}: defaults.{key} must be a positive integer")

    tasks = data.get("tasks")
    counted_ids: list[str] = []
    declared_stems: set[str] = set()
    if not isinstance(tasks, list) or not tasks:
        errors.append(f"{where}: tasks must be a non-empty list of relative task paths")
    else:
        for index, raw in enumerate(tasks):
            item = f"{where}: tasks[{index}]"
            if not isinstance(raw, str) or not raw.strip():
                errors.append(f"{item}: must be a non-empty relative path string")
                continue
            relative = PurePosixPath(raw)
            if relative.is_absolute() or ".." in relative.parts:
                errors.append(f"{item}: {raw!r} must stay inside the suite directory")
                continue
            declared_stems.add(relative.stem)
            task_path = root / relative
            if not task_path.is_file():
                errors.append(f"{item}: {raw!r} does not exist")
                continue
            try:
                task = json.loads(task_path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                errors.append(f"{item}: {raw!r} is not valid JSON: {exc.msg}")
                continue
            task_id = task.get("task_id") if isinstance(task, dict) else None
            if not isinstance(task_id, str) or not task_id.strip():
                errors.append(f"{item}: {raw!r} has no task_id")
                continue
            if task_id in counted_ids:
                errors.append(f"{item}: duplicate task id {task_id!r}")
            if relative.stem != task_id:
                errors.append(f"{item}: path stem {relative.stem!r} does not equal task_id {task_id!r}")
            counted_ids.append(task_id)

    counted = data.get("counted")
    if isinstance(counted, int) and not isinstance(counted, bool):
        if isinstance(tasks, list) and counted != len(tasks):
            errors.append(f"{where}: counted is {counted} but tasks has {len(tasks)} entries")
    else:
        errors.append(f"{where}: counted must be an integer")

    excluded = data.get("excluded")
    excluded_ids: list[str] = []
    if not isinstance(excluded, list):
        errors.append(f"{where}: excluded must be a list")
        excluded = []
    for index, entry in enumerate(excluded):
        item = f"{where}: excluded[{index}]"
        if not isinstance(entry, dict):
            errors.append(f"{item}: must be an object")
            continue
        _check_keys(entry, EXCLUDED_KEYS, item, errors)
        task_id = entry.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            errors.append(f"{item}: task_id must be a non-empty string")
        else:
            excluded_ids.append(task_id)
            if task_id in counted_ids:
                errors.append(f"{item}: task {task_id!r} is counted and cannot also be excluded")
        failure_class = entry.get("class")
        if failure_class not in FAILURE_CLASSES:
            errors.append(f"{item}: class {failure_class!r} is not a benchy.states.FailureClass value")
        elif failure_class == FailureClass.NONE.value:
            errors.append(f"{item}: class NONE cannot justify an exclusion")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            errors.append(f"{item}: reason must be a non-empty string")
        _validate_evidence(entry.get("evidence"), root, item, errors)

    health = data.get("health")
    if not isinstance(health, dict):
        errors.append(f"{where}: health must be an object keyed by task id")
    else:
        for task_id, entry in health.items():
            item = f"{where}: health[{task_id!r}]"
            if task_id not in counted_ids and task_id not in excluded_ids:
                errors.append(f"{item}: not a counted or excluded task id")
            if not isinstance(entry, dict):
                errors.append(f"{item}: must be an object")
                continue
            _check_keys(entry, HEALTH_KEYS, item, errors)
            status = entry.get("status")
            if status not in HEALTH_STATUSES:
                errors.append(f"{item}: status must be one of {', '.join(HEALTH_STATUSES)}")
                continue
            if status == "unmeasured":
                if "measured_at" in entry:
                    errors.append(f"{item}: unmeasured status must not carry measured_at")
                if "evidence" in entry:
                    errors.append(f"{item}: unmeasured status must not carry evidence")
                continue
            measured_at = entry.get("measured_at")
            if not isinstance(measured_at, str) or not _DATE.fullmatch(measured_at):
                errors.append(f"{item}: {status} status requires measured_at as YYYY-MM-DD")
            else:
                try:
                    date.fromisoformat(measured_at)
                except ValueError:
                    errors.append(f"{item}: measured_at {measured_at!r} is not a real date")
            _validate_evidence(entry.get("evidence"), root, item, errors)
        for task_id in counted_ids:
            if task_id not in health:
                errors.append(f"{where}: counted task {task_id!r} has no health entry")

    tasks_dir = root / "tasks"
    if tasks_dir.is_dir():
        for task_file in sorted(tasks_dir.glob("*.json")):
            if task_file.stem in declared_stems or task_file.stem in excluded_ids:
                continue
            errors.append(
                f"{where}: task file {task_file.name!r} is neither counted nor covered by an exclusion record"
            )
    return errors


def validate_suite(name: str, root: str | Path | None = None) -> list[str]:
    """Validate the named suite; raises :class:`SuiteNotFound` when unreadable."""
    return validate_manifest_file(load_suite(name, root).manifest_path)
