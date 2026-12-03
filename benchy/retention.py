"""Retention, cleanup, and disk safety.

Deletion is deliberately conservative. The rules in this module are the
contract for ``benchy clean`` and for the pre-run disk preflight:

* A run is eligible only when it is terminal, older than the cutoff, not
  holding an ``ACTIVE`` lease, and not the newest ``keep_last`` runs.
* A run with a **verified** evidence bundle referenced by its report is never
  removed, at any age.
* Artifacts are content-addressed, so a blob is removed only when no surviving
  run references it.
* Docker containers are removed only when they carry
  ``benchy.managed=true`` *and* their name starts with ``benchy-`` *and* they
  are stopped.
* Docker images are removed only when every tag starts with a managed benchy
  prefix (``benchy-harness-`` for harness images, ``benchy-git-`` for the
  derived git-capable execution images) and no container references the image.
* The home directory, database, repositories, configuration, reports of
  retained runs, and every unknown container/image are never touched.

Everything is planned before it is applied. ``--dry-run`` returns the same
plan and performs no writes, file removals, or Docker calls that mutate state.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.config import Settings
from benchy.errors import NotFound
from benchy.states import RunStatus
from benchy.store import Store

DEFAULT_OLDER_THAN_S = 30 * 24 * 60 * 60
DEFAULT_KEEP_LAST = 10
CONTAINER_NAME_PREFIX = "benchy-"
CONTAINER_OWNER_LABEL = "benchy.managed"
CONTAINER_OWNER_VALUE = "true"
IMAGE_TAG_PREFIX = "benchy-harness-"
# Every tag on an image must match one of these prefixes. A derived execution
# image (``benchy-git-<digest>``, one per base image id) is as much benchy's as
# a harness image, so retention owns it instead of leaking it forever. Never
# add a prefix here that a user or third party could also produce.
IMAGE_TAG_PREFIXES: tuple[str, ...] = (IMAGE_TAG_PREFIX, "benchy-git-")
RUN_DIR_RE = re.compile(r"^run_[A-Za-z0-9_-]+$")
# Event streams that are not runs (onboarding gates and node lifecycle write
# policy/audit events under these ids). Their mirror directories are never
# retention material.
RESERVED_RUN_DIRS = frozenset({"run_onboarding", "run_worker"})
TERMINAL_STATUSES = frozenset(
    {RunStatus.COMPLETED.value, RunStatus.FAILED.value, RunStatus.CANCELLED.value}
)
STOPPED_CONTAINER_STATES = frozenset({"exited", "created", "dead"})

NEVER_DELETED = (
    "active or unfinished runs (DRAFT, PLANNED, QUEUED, RUNNING, PAUSED)",
    "runs holding an ACTIVE lease",
    "runs with a verified evidence bundle referenced by their report",
    "the BENCHY_HOME directory, database, repositories, and configuration",
    "internal audit event streams (run_onboarding, run_worker)",
    "reports and bundles of runs that are not themselves removed",
    "artifact blobs referenced by any surviving run",
    "running or paused Docker containers",
    "Docker containers without label benchy.managed=true or without a benchy- name",
    "Docker images not named benchy-harness-* or benchy-git-* (including all benchmark base images)",
    "Docker images used by any container",
)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw]?)\s*$", re.IGNORECASE)
_DURATION_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


class RetentionError(ValueError):
    """Invalid retention policy input."""


class DockerUnavailable(RuntimeError):
    """Docker is not installed or the daemon is unreachable."""


def parse_duration(text: str, *, default: Optional[float] = None) -> float:
    """Parse ``90s``, ``30m``, ``12h``, ``7d``, ``2w``, or plain seconds."""
    if text is None or str(text).strip() == "":
        if default is not None:
            return float(default)
        raise RetentionError("a duration is required (for example 30d)")
    raw = str(text).strip()
    match = _DURATION_RE.match(raw)
    if not match:
        raise RetentionError(
            f"invalid duration {text!r}; use seconds or a suffix such as 30m, 12h, 7d"
        )
    return float(match.group(1)) * _DURATION_UNITS[match.group(2).lower()]


def human_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    if seconds >= 86400 and seconds % 86400 == 0:
        return f"{int(seconds // 86400)}d"
    if seconds >= 3600 and seconds % 3600 == 0:
        return f"{int(seconds // 3600)}h"
    if seconds >= 60 and seconds % 60 == 0:
        return f"{int(seconds // 60)}m"
    return f"{int(seconds)}s"


def human_bytes(value: float) -> str:
    size = float(max(0, value))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


# ---------------------------------------------------------------------------
# Disk safety
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiskStatus:
    path: str
    total_bytes: int
    free_bytes: int
    level: str  # ok | warn | error | unknown
    message: str
    warn_free_bytes: int = 0
    error_free_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.level != "error"

    @property
    def free_ratio(self) -> float:
        return (self.free_bytes / self.total_bytes) if self.total_bytes else 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "total_bytes": self.total_bytes,
            "free_bytes": self.free_bytes,
            "free_ratio": round(self.free_ratio, 4),
            "free_display": human_bytes(self.free_bytes),
            "total_display": human_bytes(self.total_bytes),
            "level": self.level,
            "message": self.message,
            "warn_free_bytes": self.warn_free_bytes,
            "error_free_bytes": self.error_free_bytes,
        }


def _nearest_existing(path: Path) -> Optional[Path]:
    candidate = path
    while True:
        try:
            if candidate.exists():
                return candidate
        except OSError:
            return None
        if candidate.parent == candidate:
            return None
        candidate = candidate.parent


def check_disk(
    path: str | os.PathLike[str],
    *,
    warn_gb: float = 10.0,
    error_gb: float = 2.0,
    warn_ratio: float = 0.10,
    error_ratio: float = 0.02,
    statvfs: Optional[Callable[[Any], Any]] = None,
) -> DiskStatus:
    """Measure free space and classify it against warn/error thresholds.

    A threshold of 0 disables that level. Ratio thresholds keep small disks
    honest when an absolute GB value would never trigger. Any filesystem error
    is reported as ``unknown`` and never blocks a run.
    """
    target = _nearest_existing(Path(path)) or Path(path)
    warn_bytes = int(max(0.0, warn_gb) * 1024**3)
    error_bytes = int(max(0.0, error_gb) * 1024**3)
    probe = statvfs or os.statvfs
    try:
        stats = probe(str(target))
        total = int(stats.f_blocks * stats.f_frsize)
        free = int(stats.f_bavail * stats.f_frsize)
    except (OSError, ValueError) as exc:
        return DiskStatus(
            path=str(target),
            total_bytes=0,
            free_bytes=0,
            level="unknown",
            message=f"could not read free space for {target}: {exc}",
            warn_free_bytes=warn_bytes,
            error_free_bytes=error_bytes,
        )
    ratio = (free / total) if total else 0.0
    level = "ok"
    if error_gb > 0 and free < error_bytes:
        level = "error"
    elif error_ratio > 0 and total and ratio < error_ratio:
        level = "error"
    elif warn_gb > 0 and free < warn_bytes:
        level = "warn"
    elif warn_ratio > 0 and total and ratio < warn_ratio:
        level = "warn"
    if level == "error":
        message = (
            f"critically low disk: {human_bytes(free)} free "
            f"({ratio:.1%} of {human_bytes(total)}) at {target}; "
            "refusing to start a run. Free space with `benchy clean --dry-run`"
        )
    elif level == "warn":
        message = (
            f"low disk: {human_bytes(free)} free "
            f"({ratio:.1%} of {human_bytes(total)}) at {target}; "
            "consider `benchy clean --dry-run`"
        )
    else:
        message = (
            f"disk ok: {human_bytes(free)} free "
            f"({ratio:.1%} of {human_bytes(total)}) at {target}"
        )
    return DiskStatus(
        path=str(target),
        total_bytes=total,
        free_bytes=free,
        level=level,
        message=message,
        warn_free_bytes=warn_bytes,
        error_free_bytes=error_bytes,
    )


def disk_preflight(
    settings: Settings, *, statvfs: Optional[Callable[[Any], Any]] = None
) -> DiskStatus:
    """Check the filesystem that holds BENCHY_HOME before a run starts."""
    return check_disk(
        settings.home,
        warn_gb=float(getattr(settings, "disk_warn_gb", 10.0) or 0.0),
        error_gb=float(getattr(settings, "disk_error_gb", 2.0) or 0.0),
        statvfs=statvfs,
    )


# ---------------------------------------------------------------------------
# Docker inventory
# ---------------------------------------------------------------------------


def _normalise_name(name: str) -> str:
    return str(name or "").strip().lstrip("/")


def _parse_timestamp(value: Any) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    if re.fullmatch(r"\d+(?:\.\d+)?", text):
        return float(text)
    # Docker emits nanoseconds; Python before 3.11 only accepts 3/6 digits.
    text = re.sub(r"Z$", "+00:00", text)
    match = re.match(r"^(.*?)(\.\d+)?(\+00:00|-\d{2}:\d{2})?$", text)
    if match and match.group(2):
        fraction = (match.group(2) + "000000")[:7]
        text = match.group(1) + fraction + (match.group(3) or "")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def container_is_owned(container: dict[str, Any]) -> bool:
    """Strict ownership: benchy- name prefix *and* the managed label."""
    name = _normalise_name(container.get("name", ""))
    labels = container.get("labels") or {}
    return name.startswith(CONTAINER_NAME_PREFIX) and str(
        labels.get(CONTAINER_OWNER_LABEL, "")
    ) == CONTAINER_OWNER_VALUE


def image_is_owned(image: dict[str, Any]) -> bool:
    """Strict ownership: every real tag starts with a managed benchy prefix.

    An image with one foreign tag is protected even if it also has a benchy
    tag, because removing by id would delete the shared content.
    """
    tags = [str(tag) for tag in (image.get("repo_tags") or []) if tag]
    real = [tag for tag in tags if not tag.startswith("<none>")]
    if not real:
        return False
    return all(
        any(
            tag.rsplit(":", 1)[0].startswith(prefix)
            for prefix in IMAGE_TAG_PREFIXES
        )
        for tag in real
    )


def _container_state(container: dict[str, Any]) -> str:
    return str(container.get("state") or "").strip().lower()


def _normalise_container(item: dict[str, Any]) -> dict[str, Any]:
    state = item.get("State") or {}
    config = item.get("Config") or {}
    return {
        "id": str(item.get("Id") or ""),
        "name": _normalise_name(str(item.get("Name") or "")),
        "state": str(state.get("Status") if isinstance(state, dict) else state or ""),
        "labels": dict(config.get("Labels") or {}),
        "created_at": _parse_timestamp(item.get("Created")),
    }


def _normalise_image(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item.get("Id") or ""),
        "repo_tags": list(item.get("RepoTags") or []),
        "labels": dict((item.get("Config") or {}).get("Labels") or {}),
        "created_at": _parse_timestamp(item.get("Created")),
    }


class DockerInventory:
    """Small, injectable Docker CLI adapter used by retention."""

    def __init__(
        self,
        runner: Optional[Callable[..., subprocess.CompletedProcess[str]]] = None,
    ):
        self._runner = runner or self._default_runner

    @staticmethod
    def _default_runner(*args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        try:
            return subprocess.run(
                ["docker", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise DockerUnavailable("docker CLI not found on PATH") from exc
        except subprocess.SubprocessError as exc:
            raise DockerUnavailable(f"docker command failed: {exc}") from exc

    def _run(self, *args: str, timeout: int = 60) -> subprocess.CompletedProcess[str]:
        return self._runner(*args, timeout=timeout)

    def _inspect(self, kind: str, ids: list[str]) -> list[dict[str, Any]]:
        if not ids:
            return []
        proc = self._run(kind, "inspect", *ids, timeout=120)
        if proc.returncode != 0:
            raise DockerUnavailable((proc.stderr or proc.stdout or "docker inspect failed").strip())
        try:
            payload = json.loads(proc.stdout or "[]")
        except json.JSONDecodeError as exc:
            raise DockerUnavailable(f"docker inspect returned invalid JSON: {exc}") from exc
        return [item for item in payload if isinstance(item, dict)]

    def containers(self) -> list[dict[str, Any]]:
        proc = self._run("ps", "-aq", timeout=60)
        if proc.returncode != 0:
            raise DockerUnavailable((proc.stderr or proc.stdout or "docker ps failed").strip())
        ids = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        return [_normalise_container(item) for item in self._inspect("container", ids)]

    def images(self) -> list[dict[str, Any]]:
        proc = self._run("images", "-q", "--no-trunc", timeout=60)
        if proc.returncode != 0:
            raise DockerUnavailable((proc.stderr or proc.stdout or "docker images failed").strip())
        ids = sorted({line.strip() for line in (proc.stdout or "").splitlines() if line.strip()})
        return [_normalise_image(item) for item in self._inspect("image", ids)]

    def image_in_use(self, image_id: str) -> bool:
        proc = self._run("ps", "-aq", "--filter", f"ancestor={image_id}", timeout=60)
        if proc.returncode != 0:
            # Unknown usage is treated as "in use": never remove on doubt.
            return True
        return bool((proc.stdout or "").strip())

    def remove_container(self, container_id: str) -> bool:
        inspected = self._inspect("container", [container_id])
        if not inspected:
            return False
        container = _normalise_container(inspected[0])
        if not container_is_owned(container):
            return False
        if _container_state(container) not in STOPPED_CONTAINER_STATES:
            return False
        proc = self._run("rm", container["id"], timeout=120)
        return proc.returncode == 0

    def remove_image(self, image_id: str) -> bool:
        inspected = self._inspect("image", [image_id])
        if not inspected:
            return False
        image = _normalise_image(inspected[0])
        if not image_is_owned(image):
            return False
        if self.image_in_use(image["id"]):
            return False
        proc = self._run("image", "rm", image["id"], timeout=180)
        return proc.returncode == 0

    def available(self) -> bool:
        try:
            proc = self._run("version", "--format", "{{.Server.Version}}", timeout=15)
        except DockerUnavailable:
            return False
        return proc.returncode == 0


def default_docker_inventory() -> DockerInventory:
    return DockerInventory()


# ---------------------------------------------------------------------------
# Retention plan / apply
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RetentionOptions:
    runs: bool = True
    artifacts: bool = True
    images: bool = True
    containers: bool = True
    older_than_s: float = DEFAULT_OLDER_THAN_S
    keep_last: int = DEFAULT_KEEP_LAST
    dry_run: bool = True

    @property
    def scopes(self) -> list[str]:
        selected = []
        if self.runs:
            selected.append("runs")
        if self.artifacts:
            selected.append("artifacts")
        if self.images:
            selected.append("images")
        if self.containers:
            selected.append("containers")
        return selected


def _tree_size(path: Path) -> int:
    """Size of a file or directory; unreadable entries count as zero."""
    try:
        if path.is_file():
            return path.stat().st_size
        if not path.is_dir():
            return 0
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda _exc: None):
        for name in files:
            try:
                total += (Path(root) / name).stat().st_size
            except OSError:
                continue
    return total


def _run_dir(settings: Settings, run_id: str) -> Optional[Path]:
    """Resolve a run directory without ever escaping ``runs_dir``."""
    root = settings.runs_dir.resolve()
    candidate = (settings.runs_dir / run_id).resolve()
    if candidate.parent != root:
        return None
    return candidate


class RetentionService:
    def __init__(
        self,
        settings: Settings,
        store: Optional[Store] = None,
        *,
        docker: Optional[DockerInventory] = None,
        now_fn: Callable[[], float] = time.time,
    ):
        self.settings = settings
        self.store = store
        self.docker = docker
        self._now = now_fn
        self._docker_error = ""

    # -- planning ---------------------------------------------------------

    def plan(self, options: RetentionOptions) -> dict[str, Any]:
        now = float(self._now())
        cutoff = now - max(0.0, float(options.older_than_s))
        payload: dict[str, Any] = {
            "dry_run": bool(options.dry_run),
            "generated_at": now,
            "policy": {
                "scopes": options.scopes,
                "older_than": human_duration(options.older_than_s),
                "older_than_s": float(options.older_than_s),
                "keep_last": int(options.keep_last),
                "cutoff": cutoff,
            },
            "disk": check_disk(
                self.settings.home,
                warn_gb=float(getattr(self.settings, "disk_warn_gb", 10.0) or 0.0),
                error_gb=float(getattr(self.settings, "disk_error_gb", 2.0) or 0.0),
            ).to_dict(),
            "never_deleted": list(NEVER_DELETED),
            "errors": [],
            "skipped": [],
            "runs": self._skip_scope("runs", options),
            "artifacts": self._skip_scope("artifacts", options),
            "images": self._skip_scope("images", options),
            "containers": self._skip_scope("containers", options),
        }
        # Runs must be planned first: artifact references depend on survivors.
        if options.runs:
            payload["runs"] = self._plan_runs(cutoff, options.keep_last)
        if options.artifacts:
            payload["artifacts"] = self._plan_artifacts(
                cutoff, set(payload["runs"].get("delete_ids") or [])
            )
        if options.containers:
            payload["containers"] = self._plan_containers(cutoff, options.keep_last)
        if options.images:
            payload["images"] = self._plan_images(cutoff, options.keep_last)
        payload["ok"] = not payload["errors"]
        return payload

    @staticmethod
    def _skip_scope(name: str, options: RetentionOptions) -> dict[str, Any]:
        selected = getattr(options, name)
        return {
            "available": True,
            "selected": selected,
            "candidates": [],
            "kept": [],
            "deleted": [],
            "skipped": [],
            "ignored": 0,
            "bytes": 0,
            "would_delete": 0,
        }

    def _plan_runs(self, cutoff: float, keep_last: int) -> dict[str, Any]:
        result: dict[str, Any] = {
            # Orphan run directories can be swept even without a database.
            "available": True,
            "selected": True,
            "candidates": [],
            "kept": [],
            "deleted": [],
            "skipped": [],
            "bytes": 0,
            "would_delete": 0,
            "delete_ids": [],
        }
        if self.store is None:
            result["note"] = "no local database; database-backed runs are not swept"
        all_runs = self.store.list_all_runs() if self.store is not None else []
        active = self.store.active_run_ids() if self.store is not None else set()
        known_ids = {run.run_id for run in all_runs}
        candidates: list[dict[str, Any]] = []
        protected: list[dict[str, Any]] = []

        for run in all_runs:
            status = run.status.value
            bundle = (run.recovery or {}).get("bundle") or {}
            if status not in TERMINAL_STATUSES:
                protected.append({"run_id": run.run_id, "status": status, "reason": "active run"})
                continue
            if run.run_id in active:
                protected.append(
                    {"run_id": run.run_id, "status": status, "reason": "active lease"}
                )
                continue
            if bundle.get("verified") is True and str(bundle.get("path") or "").strip():
                protected.append(
                    {
                        "run_id": run.run_id,
                        "status": status,
                        "reason": "verified evidence bundle",
                    }
                )
                continue
            reference = float(run.finished_at or run.updated_at or run.created_at or 0.0)
            if reference > cutoff:
                protected.append(
                    {
                        "run_id": run.run_id,
                        "status": status,
                        "reason": "newer than the cutoff",
                    }
                )
                continue
            candidates.append(
                {
                    "run_id": run.run_id,
                    "status": status,
                    "created_at": run.created_at,
                    "finished_at": run.finished_at,
                    "reference_at": reference,
                    "age_s": max(0.0, self._now() - reference),
                    "reason": "terminal run older than cutoff",
                    "source": "database",
                    "dir": str(_run_dir(self.settings, run.run_id) or ""),
                }
            )

        # The newest N surviving runs are retained regardless of age.
        keep = max(0, int(keep_last or 0))
        candidates.sort(key=lambda item: item.get("reference_at") or 0.0, reverse=True)
        if keep and len(candidates) > keep:
            for item in candidates[:keep]:
                item["reason"] = "keep-last"
                protected.append(item)
            candidates = candidates[keep:]

        # A surviving run that names a baseline keeps that baseline.
        baseline_refs: dict[str, str] = {}
        for run in all_runs:
            baseline = getattr(run.spec, "baseline_run_id", "") or ""
            if baseline and run.run_id not in {item["run_id"] for item in candidates}:
                baseline_refs.setdefault(baseline, run.run_id)
        if baseline_refs:
            retained_candidates = []
            for item in candidates:
                if item["run_id"] in baseline_refs:
                    item["reason"] = f"baseline referenced by {baseline_refs[item['run_id']]}"
                    protected.append(item)
                else:
                    retained_candidates.append(item)
            candidates = retained_candidates

        # Orphan run directories (no database row) are swept only when their
        # name matches the run id shape and they are older than the cutoff.
        orphan_dirs: list[dict[str, Any]] = []
        try:
            entries = sorted(self.settings.runs_dir.iterdir())
        except OSError:
            entries = []
        for entry in entries:
            try:
                is_dir = entry.is_dir()
                is_link = entry.is_symlink()
            except OSError:
                continue
            if (
                not is_dir
                or is_link
                or entry.name in known_ids
                or entry.name in RESERVED_RUN_DIRS
                or not RUN_DIR_RE.match(entry.name)
            ):
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            if mtime > cutoff:
                continue
            orphan_dirs.append(
                {
                    "run_id": entry.name,
                    "status": "ORPHAN_DIR",
                    "created_at": mtime,
                    "finished_at": None,
                    "reference_at": mtime,
                    "age_s": max(0.0, self._now() - mtime),
                    "reason": "orphan run directory older than cutoff",
                    "source": "orphan-directory",
                    "dir": str(entry),
                    "bytes": _tree_size(entry),
                }
            )
        candidates.extend(orphan_dirs)

        for item in candidates:
            if not item.get("bytes"):
                item["bytes"] = _tree_size(Path(item["dir"])) if item.get("dir") else 0
        result["candidates"] = candidates
        result["kept"] = protected
        result["bytes"] = sum(int(item.get("bytes") or 0) for item in candidates)
        result["would_delete"] = len(candidates)
        result["delete_ids"] = [item["run_id"] for item in candidates]
        return result

    def _plan_artifacts(self, cutoff: float, deleting_runs: set[str]) -> dict[str, Any]:
        result: dict[str, Any] = {
            "available": True,
            "selected": True,
            "candidates": [],
            "kept": [],
            "deleted": [],
            "skipped": [],
            "ignored": 0,
            "bytes": 0,
            "would_delete": 0,
        }
        usage = self.store.artifact_usage() if self.store is not None else {}
        rows = {row["sha256"]: row for row in (self.store.artifact_rows() if self.store else [])}
        survivors: dict[str, set[str]] = {}
        for sha, run_ids in usage.items():
            remaining = run_ids - deleting_runs
            if remaining:
                survivors[sha] = remaining

        candidates: list[dict[str, Any]] = []
        seen: set[str] = set()
        blobs_root = self.settings.artifacts_dir / "blobs"
        try:
            prefix_dirs = sorted(p for p in blobs_root.iterdir() if p.is_dir())
        except OSError:
            prefix_dirs = []
        for prefix_dir in prefix_dirs:
            try:
                blobs = sorted(p for p in prefix_dir.iterdir() if p.is_file())
            except OSError:
                continue
            for blob in blobs:
                sha = blob.name
                if sha in seen:
                    continue
                try:
                    mtime = blob.stat().st_mtime
                    size = blob.stat().st_size
                except OSError:
                    continue
                if sha in survivors:
                    # Referenced blobs are always kept. Old ones are listed so
                    # the plan proves the reference check ran; the count covers
                    # the rest without dumping every artifact into JSON.
                    if mtime <= cutoff:
                        result["kept"].append(
                            {"sha256": sha, "reason": "referenced by a surviving run"}
                        )
                    seen.add(sha)
                    continue
                if mtime > cutoff:
                    continue
                seen.add(sha)
                row = rows.get(sha)
                candidates.append(
                    {
                        "sha256": sha,
                        "path": str(blob),
                        "size": int(size),
                        "created_at": row.get("created_at") if row else mtime,
                        "reason": (
                            "unreferenced artifact"
                            if row
                            else "orphan blob (no artifact index row)"
                        ),
                        "db_row": bool(row),
                    }
                )
        # Index rows without a file are still inconsistent state worth clearing.
        for sha, row in rows.items():
            if sha in seen or sha in survivors:
                continue
            if float(row.get("created_at") or 0.0) > cutoff:
                continue
            seen.add(sha)
            candidates.append(
                {
                    "sha256": sha,
                    "path": str(self.settings.artifacts_dir / "blobs" / sha[:2] / sha),
                    "size": int(row.get("size") or 0),
                    "created_at": row.get("created_at"),
                    "reason": "artifact index row without references",
                    "db_row": True,
                    "missing_file": True,
                }
            )
        # Partial writes left in artifacts/tmp.
        tmp_dir = self.settings.artifacts_dir / "tmp"
        try:
            tmp_files = sorted(p for p in tmp_dir.iterdir() if p.is_file())
        except OSError:
            tmp_files = []
        for item in tmp_files:
            try:
                mtime = item.stat().st_mtime
                size = item.stat().st_size
            except OSError:
                continue
            if mtime > cutoff:
                continue
            candidates.append(
                {
                    "sha256": "",
                    "path": str(item),
                    "size": int(size),
                    "created_at": mtime,
                    "reason": "stale partial artifact write",
                    "db_row": False,
                    "tmp": True,
                }
            )
        result["kept_count"] = len(survivors)
        result["candidates"] = candidates
        result["bytes"] = sum(int(item.get("size") or 0) for item in candidates)
        result["would_delete"] = len(candidates)
        return result

    def _plan_containers(self, cutoff: float, keep_last: int) -> dict[str, Any]:
        result = self._skip_scope("containers", RetentionOptions(containers=True))
        inventory, error = self._containers()
        result["available"] = inventory is not None
        if inventory is None:
            result["error"] = error or "docker unavailable"
            return result
        candidates: list[dict[str, Any]] = []
        protected: list[dict[str, Any]] = []
        ignored = 0
        for container in inventory:
            entry = {
                "id": container.get("id", ""),
                "name": container.get("name", ""),
                "state": container.get("state", ""),
                "created_at": container.get("created_at", 0.0),
            }
            if not container_is_owned(container):
                # Unknown containers are counted, never listed as candidates.
                ignored += 1
                continue
            if _container_state(container) not in STOPPED_CONTAINER_STATES:
                protected.append({**entry, "reason": "container is running or paused"})
                continue
            if float(container.get("created_at") or 0.0) > cutoff:
                protected.append({**entry, "reason": "newer than the cutoff"})
                continue
            candidates.append({**entry, "reason": "stale benchy-owned container"})
        keep = max(0, int(keep_last or 0))
        candidates.sort(key=lambda item: item.get("created_at") or 0.0, reverse=True)
        if keep and len(candidates) > keep:
            protected.extend({**item, "reason": "keep-last"} for item in candidates[:keep])
            candidates = candidates[keep:]
        result["candidates"] = candidates
        result["kept"] = protected
        result["ignored"] = ignored
        result["would_delete"] = len(candidates)
        return result

    def _plan_images(self, cutoff: float, keep_last: int) -> dict[str, Any]:
        result = self._skip_scope("images", RetentionOptions(images=True))
        inventory, error = self._images()
        result["available"] = inventory is not None
        if inventory is None:
            result["error"] = error or "docker unavailable"
            return result
        candidates: list[dict[str, Any]] = []
        protected: list[dict[str, Any]] = []
        ignored = 0
        for image in inventory:
            entry = {
                "id": image.get("id", ""),
                "repo_tags": list(image.get("repo_tags") or []),
                "created_at": image.get("created_at", 0.0),
            }
            if not image_is_owned(image):
                # Benchmark base images and unrelated tags are never candidates.
                ignored += 1
                continue
            if self._image_in_use(image.get("id", "")):
                protected.append({**entry, "reason": "used by a container"})
                continue
            if float(image.get("created_at") or 0.0) > cutoff:
                protected.append({**entry, "reason": "newer than the cutoff"})
                continue
            candidates.append({**entry, "reason": "stale benchy-owned image"})
        keep = max(0, int(keep_last or 0))
        candidates.sort(key=lambda item: item.get("created_at") or 0.0, reverse=True)
        if keep and len(candidates) > keep:
            protected.extend({**item, "reason": "keep-last"} for item in candidates[:keep])
            candidates = candidates[keep:]
        result["candidates"] = candidates
        result["kept"] = protected
        result["ignored"] = ignored
        result["would_delete"] = len(candidates)
        return result

    # -- docker helpers ---------------------------------------------------

    def _inventory(self) -> Optional[DockerInventory]:
        return self.docker

    def _containers(self) -> tuple[Optional[list[dict[str, Any]]], str]:
        docker = self._inventory()
        if docker is None:
            return None, "docker inventory not configured"
        try:
            return docker.containers(), ""
        except DockerUnavailable as exc:
            return None, str(exc)

    def _images(self) -> tuple[Optional[list[dict[str, Any]]], str]:
        docker = self._inventory()
        if docker is None:
            return None, "docker inventory not configured"
        try:
            return docker.images(), ""
        except DockerUnavailable as exc:
            return None, str(exc)

    def _image_in_use(self, image_id: str) -> bool:
        docker = self._inventory()
        if docker is None or not image_id:
            return True
        try:
            return docker.image_in_use(image_id)
        except DockerUnavailable:
            return True

    # -- applying ---------------------------------------------------------

    def apply(self, plan: dict[str, Any]) -> dict[str, Any]:
        """Execute a plan. Never re-selects: only the planned items are touched."""
        plan["dry_run"] = False
        plan["applied_at"] = float(self._now())
        for name in ("runs", "artifacts", "containers", "images"):
            scope = plan.get(name) or {}
            if not scope.get("selected") or not scope.get("available"):
                continue
            if name == "runs":
                self._apply_runs(scope, plan)
            elif name == "artifacts":
                self._apply_artifacts(scope, plan)
            elif name == "containers":
                self._apply_containers(scope, plan)
            elif name == "images":
                self._apply_images(scope, plan)
        plan["ok"] = not plan.get("errors")
        return plan

    def _apply_runs(self, scope: dict[str, Any], plan: dict[str, Any]) -> None:
        for item in scope.get("candidates", []):
            run_id = str(item.get("run_id") or "")
            deleted = {
                "run_id": run_id,
                "source": item.get("source", "database"),
                "bytes": int(item.get("bytes") or 0),
            }
            try:
                if item.get("source") == "database" and self.store is not None:
                    # Re-check at apply time: a run can be resumed, can acquire
                    # a lease, or can finish finalization between plan and apply.
                    try:
                        current = self.store.get_run(run_id)
                    except NotFound:
                        current = None
                    if current is not None:
                        bundle = (current.recovery or {}).get("bundle") or {}
                        protected_now = (
                            current.status.value not in TERMINAL_STATUSES
                            or run_id in self.store.active_run_ids()
                            or (
                                bundle.get("verified") is True
                                and str(bundle.get("path") or "").strip()
                            )
                        )
                        if protected_now:
                            scope.setdefault("skipped", []).append(
                                {
                                    "run_id": run_id,
                                    "reason": "became protected between plan and apply",
                                }
                            )
                            continue
                    self.store.delete_run(run_id)
                path = _run_dir(self.settings, run_id)
                if path is not None and path.is_dir():
                    # Re-check: a directory that appeared after planning and
                    # is not a planned run must not be removed.
                    if path.name == run_id and path.parent == self.settings.runs_dir.resolve():
                        shutil.rmtree(path)
                deleted["removed"] = True
            except Exception as exc:  # noqa: BLE001 - report, continue sweeping
                deleted["removed"] = False
                deleted["error"] = f"{type(exc).__name__}: {exc}"
                plan["errors"].append({"scope": "runs", "id": run_id, "error": deleted["error"]})
            scope.setdefault("deleted", []).append(deleted)

    def _apply_artifacts(self, scope: dict[str, Any], plan: dict[str, Any]) -> None:
        db_shas: list[str] = []
        for item in scope.get("candidates", []):
            path = Path(str(item.get("path") or ""))
            sha = str(item.get("sha256") or "")
            try:
                # Re-check at apply time: a concurrent run may have recorded
                # this artifact after the plan was computed.
                if sha and self.store is not None and self.store.artifact_referenced(sha):
                    scope.setdefault("skipped", []).append(
                        {"path": str(path), "reason": "artifact became referenced after planning"}
                    )
                    continue
                removed_file = False
                if path.is_file():
                    path.unlink()
                    removed_file = True
                    # Remove empty shard directories, but never the artifact
                    # root or the tmp staging directory itself.
                    protected_dirs = {
                        self.settings.artifacts_dir.resolve(),
                        (self.settings.artifacts_dir / "tmp").resolve(),
                    }
                    try:
                        if path.parent.resolve() not in protected_dirs:
                            path.parent.rmdir()  # only succeeds when empty
                    except OSError:
                        pass
                row_removed = bool(
                    item.get("db_row") and item.get("sha256") and self.store is not None
                )
                if row_removed:
                    db_shas.append(str(item["sha256"]))
                if removed_file or row_removed:
                    scope.setdefault("deleted", []).append(
                        {
                            "sha256": item.get("sha256", ""),
                            "path": str(path),
                            "size": item.get("size", 0),
                        }
                    )
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                scope.setdefault("skipped", []).append({"path": str(path), "error": error})
                plan["errors"].append({"scope": "artifacts", "id": str(path), "error": error})
        if db_shas and self.store is not None:
            try:
                self.store.delete_artifacts(sorted(set(db_shas)))
            except Exception as exc:  # noqa: BLE001
                plan["errors"].append(
                    {"scope": "artifacts", "id": "database", "error": f"{type(exc).__name__}: {exc}"}
                )

    def _apply_containers(self, scope: dict[str, Any], plan: dict[str, Any]) -> None:
        docker = self._inventory()
        for item in scope.get("candidates", []):
            container_id = str(item.get("id") or "")
            if docker is None:
                break
            try:
                if docker.remove_container(container_id):
                    scope.setdefault("deleted", []).append({"id": container_id, "name": item.get("name")})
                else:
                    scope.setdefault("skipped", []).append(
                        {"id": container_id, "reason": "state or ownership changed at apply time"}
                    )
            except DockerUnavailable as exc:
                plan["errors"].append({"scope": "containers", "id": container_id, "error": str(exc)})

    def _apply_images(self, scope: dict[str, Any], plan: dict[str, Any]) -> None:
        docker = self._inventory()
        for item in scope.get("candidates", []):
            image_id = str(item.get("id") or "")
            if docker is None:
                break
            try:
                if docker.remove_image(image_id):
                    scope.setdefault("deleted", []).append(
                        {"id": image_id, "repo_tags": item.get("repo_tags", [])}
                    )
                else:
                    scope.setdefault("skipped", []).append(
                        {"id": image_id, "reason": "state, tags, or usage changed at apply time"}
                    )
            except DockerUnavailable as exc:
                plan["errors"].append({"scope": "images", "id": image_id, "error": str(exc)})


def clean(
    settings: Settings,
    store: Optional[Store],
    options: RetentionOptions,
    *,
    docker: Optional[DockerInventory] = None,
) -> dict[str, Any]:
    """Plan and (unless dry-run) apply one retention sweep."""
    service = RetentionService(settings, store, docker=docker)
    plan = service.plan(options)
    if options.dry_run:
        return plan
    return service.apply(plan)


def summarize(plan: dict[str, Any]) -> str:
    """Human-readable summary for the CLI (no mutation)."""
    policy = plan.get("policy") or {}
    header = "Benchy clean (dry run — no changes)" if plan.get("dry_run") else "Benchy clean"
    lines = [header, ""]
    lines.append(
        f"policy    older than {policy.get('older_than')}, keep last "
        f"{policy.get('keep_last')}, scopes: {', '.join(policy.get('scopes') or [])}"
    )
    disk = plan.get("disk") or {}
    lines.append(f"disk      {disk.get('message', '')}")
    for name in ("runs", "artifacts", "images", "containers"):
        scope = plan.get(name) or {}
        if not scope.get("selected"):
            continue
        if not scope.get("available"):
            lines.append(
                f"{name:<9} skipped: {scope.get('error') or scope.get('note') or 'unavailable'}"
            )
            continue
        deleted = scope.get("deleted") or []
        candidates = scope.get("candidates") or []
        ignored = int(scope.get("ignored") or 0)
        lines.append(
            f"{name:<9} {scope.get('would_delete', len(candidates))} "
            f"{'deleted' if deleted else 'would delete'}"
            + (f", {human_bytes(scope.get('bytes', 0))}" if name in {"runs", "artifacts"} else "")
            + (f", {ignored} ignored (not owned)" if ignored else "")
        )
        for item in candidates:
            label = item.get("run_id") or item.get("sha256") or item.get("name") or item.get("id")
            status = item.get("status") or item.get("state") or ""
            detail = item.get("reason", "")
            suffix = f"  {status}" if status else ""
            suffix += f"  ({detail})" if detail else ""
            lines.append(f"  {str(label)[:64]:<66}{suffix}")
        for item in scope.get("skipped") or []:
            lines.append(f"  skipped {item.get('id') or item.get('path')}: {item.get('reason', item.get('error', ''))}")
    errors = plan.get("errors") or []
    if errors:
        lines.append("")
        lines.append(f"errors    {len(errors)}")
        for error in errors:
            lines.append(f"  {error.get('scope')}/{error.get('id')}: {error.get('error')}")
    lines.append("")
    lines.append("never deleted:")
    for item in plan.get("never_deleted") or []:
        lines.append(f"  - {item}")
    return "\n".join(lines)
