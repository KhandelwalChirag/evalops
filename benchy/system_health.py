"""System observation: health checks, issue aggregation, and local capacity.

This module is the backend contract for the live dashboard (ticket T6). It is
deliberately read-only and conservative:

- probes are injectable, so tests never need a live Docker daemon or the real
  host (``SystemHealthService(..., probes={...})``);
- secrets are never returned: model endpoints expose only ``key_present``
  booleans and a sanitized base URL (no userinfo/query/fragment);
- capacity is a pure recommendation derived from CPU, memory, and container
  headroom. It is advisory: applying it changes ``settings.max_workers`` only,
  never an immutable run spec or a running plan.

Resources are host-scoped; benchmark/model/run observations are project-scoped
by the API (``project_id`` defaults to the local project).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import quote, urlsplit, urlunsplit

from benchy import __version__
from benchy.config import Settings
from benchy.hashing import short_hash
from benchy.planner import local_capacity
from benchy.states import ActionStatus, ActionType, RunStatus, TrialState

DEFAULT_TASK_CPUS = 1.0
DEFAULT_TASK_MEMORY_MB = 512
DEFAULT_MAX_CONCURRENCY = 16

ACTIVE_TRIAL_STATES = frozenset(
    {
        TrialState.PENDING,
        TrialState.PROVISIONING,
        TrialState.READY,
        TrialState.RUNNING,
        TrialState.COLLECTING,
        TrialState.VERIFYING,
    }
)
IN_USE_TRIAL_STATES = frozenset(
    {
        TrialState.PROVISIONING,
        TrialState.READY,
        TrialState.RUNNING,
        TrialState.COLLECTING,
        TrialState.VERIFYING,
    }
)
TERMINAL_RUN_STATES = frozenset(
    {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}
)

SEVERITY_RANK = {"critical": 0, "warning": 1, "info": 2}
_SEVERITY_ALIASES = {
    "critical": "critical",
    "fatal": "critical",
    "error": "critical",
    "warn": "warning",
    "warning": "warning",
    "info": "info",
    "informational": "info",
}


# ---------------------------------------------------------------------------
# Pure capacity recommendation
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConcurrencyRecommendation:
    concurrency: int
    reason: str
    capped_by: str
    safe_cap: int
    requested: Optional[int]
    per_task: dict[str, Any]
    slots: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "concurrency": self.concurrency,
            "reason": self.reason,
            "capped_by": self.capped_by,
            "safe_cap": self.safe_cap,
            "requested": self.requested,
            "per_task": dict(self.per_task),
            "slots": dict(self.slots),
        }


def recommend_concurrency(
    *,
    cpu_available: float,
    memory_available_mb: int,
    container_available: int,
    per_task_cpus: float = DEFAULT_TASK_CPUS,
    per_task_memory_mb: int = DEFAULT_TASK_MEMORY_MB,
    requested: int | None = None,
    safe_cap: int = DEFAULT_MAX_CONCURRENCY,
) -> ConcurrencyRecommendation:
    """Recommend local concurrency from CPU, memory, and container headroom.

    Pure function: no probes, filesystem, or Docker. ``requested`` is an upper
    bound (an explicit user choice is never exceeded); ``safe_cap`` is the
    hard local ceiling. The reason always names the limiting resource.
    """
    task_cpus = max(0.01, float(per_task_cpus or DEFAULT_TASK_CPUS))
    task_memory = max(1, int(per_task_memory_mb or DEFAULT_TASK_MEMORY_MB))
    safe = max(1, min(DEFAULT_MAX_CONCURRENCY, int(safe_cap or DEFAULT_MAX_CONCURRENCY)))
    cpu_slots = int(max(0.0, float(cpu_available or 0.0)) // task_cpus)
    memory_slots = int(max(0, int(memory_available_mb or 0)) // task_memory)
    container_slots = max(0, int(container_available or 0))
    requested_value = None if requested is None else max(1, int(requested))

    resource_slots = min(cpu_slots, memory_slots, container_slots)
    concurrency = min(resource_slots, safe)
    capped_by = ""
    if resource_slots <= 0:
        capped_by = "insufficient_resources"
    elif resource_slots > safe:
        capped_by = "safe_cap"
    elif requested_value is not None and requested_value < resource_slots:
        capped_by = "requested"
        concurrency = min(concurrency, requested_value)
    elif cpu_slots == resource_slots:
        capped_by = "cpu"
    elif memory_slots == resource_slots:
        capped_by = "memory"
    else:
        capped_by = "containers"

    if requested_value is not None:
        concurrency = min(concurrency, requested_value)

    detail = (
        f"{cpu_slots} slot(s) by CPU ({max(0.0, float(cpu_available or 0.0)):g} "
        f"available / {task_cpus:g} per task), {memory_slots} by memory "
        f"({max(0, int(memory_available_mb or 0))} MB / {task_memory} MB per task), "
        f"{container_slots} by containers; safe cap {safe}"
    )
    if requested_value is not None:
        detail += f"; requested {requested_value}"
    if concurrency <= 0:
        reason = f"no concurrent trial fits: {detail}"
    else:
        reason = f"recommend {concurrency} concurrent trial(s): {detail}"
        if capped_by == "safe_cap":
            reason += f"; clamped to the safe cap of {safe}"
        elif capped_by == "requested":
            reason += "; an explicit request keeps the lower value"
    return ConcurrencyRecommendation(
        concurrency=max(0, int(concurrency)),
        reason=reason,
        capped_by=capped_by,
        safe_cap=safe,
        requested=requested_value,
        per_task={"cpus": task_cpus, "memory_mb": task_memory},
        slots={
            "cpu": cpu_slots,
            "memory": memory_slots,
            "containers": container_slots,
            "resource": resource_slots,
        },
    )


def recommend_for_environment(
    *,
    cpu_available: float,
    memory_available_mb: int,
    container_available: int,
    per_task_cpus: float = DEFAULT_TASK_CPUS,
    per_task_memory_mb: int = DEFAULT_TASK_MEMORY_MB,
    requested: int | None = None,
    safe_cap: int = DEFAULT_MAX_CONCURRENCY,
    docker_required: bool = False,
    docker_reachable: bool = True,
) -> ConcurrencyRecommendation:
    """Capacity recommendation with the runtime environment folded in.

    A Docker-only host whose daemon is unreachable cannot start any sandbox, so
    its recommendation is honestly ``0`` with ``capped_by="docker"`` instead of
    a container count that would fail at start. Under a process/simulated
    runtime Docker reachability is irrelevant and the pure recommendation is
    returned unchanged.
    """
    if docker_required and not docker_reachable:
        task_cpus = max(0.01, float(per_task_cpus or DEFAULT_TASK_CPUS))
        task_memory = max(1, int(per_task_memory_mb or DEFAULT_TASK_MEMORY_MB))
        safe = max(1, min(DEFAULT_MAX_CONCURRENCY, int(safe_cap or DEFAULT_MAX_CONCURRENCY)))
        return ConcurrencyRecommendation(
            concurrency=0,
            reason=(
                "no concurrent trial fits: Docker is the configured runtime but "
                "the daemon is not reachable; no sandbox can start"
            ),
            capped_by="docker",
            safe_cap=safe,
            requested=None if requested is None else max(1, int(requested)),
            per_task={"cpus": task_cpus, "memory_mb": task_memory},
            slots={"cpu": 0, "memory": 0, "containers": 0, "resource": 0},
        )
    return recommend_concurrency(
        cpu_available=cpu_available,
        memory_available_mb=memory_available_mb,
        container_available=container_available,
        per_task_cpus=per_task_cpus,
        per_task_memory_mb=per_task_memory_mb,
        requested=requested,
        safe_cap=safe_cap,
    )


# ---------------------------------------------------------------------------
# Default probes (injectable for tests)
# ---------------------------------------------------------------------------


def _read_meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            if key not in {"MemTotal", "MemAvailable", "MemFree"}:
                continue
            parts = rest.split()
            if parts:
                values[key] = int(parts[0]) // 1024
    except (OSError, ValueError):
        pass
    return values


def default_host_probe(settings: Settings | None = None) -> dict[str, Any]:
    cpu_count = max(1, int(os.cpu_count() or 1))
    load: tuple[float, float, float] | None = None
    try:
        load = os.getloadavg()
    except (AttributeError, OSError):
        load = None
    load_1m = float(load[0]) if load else 0.0
    memory = _read_meminfo()
    total_mb = int(memory.get("MemTotal") or 0)
    available_mb = int(memory.get("MemAvailable") or memory.get("MemFree") or 0)
    path = settings.home if settings is not None else Path.cwd()
    try:
        usage = shutil.disk_usage(str(path))
        disk = {
            "path": str(path),
            "total_mb": int(usage.total // (1024 * 1024)),
            "free_mb": int(usage.free // (1024 * 1024)),
            "used_pct": round(100.0 * (usage.total - usage.free) / usage.total, 1)
            if usage.total
            else 0.0,
        }
    except OSError:
        disk = {"path": str(path), "total_mb": 0, "free_mb": 0, "used_pct": 0.0}
    return {
        "cpu": {
            "count": cpu_count,
            "load_1m": load_1m,
            "load_5m": float(load[1]) if load else 0.0,
            "load_15m": float(load[2]) if load else 0.0,
            "load_per_cpu": round(load_1m / cpu_count, 3),
        },
        "memory": {
            "total_mb": total_mb,
            "available_mb": available_mb,
            "used_pct": round(100.0 * (total_mb - available_mb) / total_mb, 1)
            if total_mb
            else 0.0,
        },
        "disk": disk,
        "source": {
            "cpu": "os.cpu_count",
            "load": "os.getloadavg" if load is not None else "unavailable",
            "memory": "/proc/meminfo" if total_mb else "unavailable",
            "disk": "shutil.disk_usage",
        },
    }


def _parse_benchy_labels(raw: str) -> dict[str, str]:
    labels: dict[str, str] = {}
    for item in str(raw or "").split(","):
        key, sep, value = item.partition("=")
        key = key.strip()
        if sep and key.startswith("benchy."):
            labels[key] = value.strip()
    return labels


def _docker_rows() -> tuple[list[dict[str, Any]], str]:
    if shutil.which("docker") is None:
        return [], "docker CLI not found"
    try:
        proc = subprocess.run(
            ["docker", "ps", "--format", "{{json .}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
    except subprocess.TimeoutExpired:
        return [], "docker ps timed out"
    except (OSError, subprocess.SubprocessError):
        return [], "docker ps could not run"
    if proc.returncode != 0:
        return [], "Docker daemon is not reachable"
    rows: list[dict[str, Any]] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            import json

            raw = json.loads(line)
        except ValueError:
            continue
        rows.append(
            {
                "id": str(raw.get("ID") or "")[:12],
                "name": str(raw.get("Names") or raw.get("Name") or ""),
                "image": str(raw.get("Image") or ""),
                "state": str(raw.get("State") or ""),
                "status": str(raw.get("Status") or ""),
                "labels": _parse_benchy_labels(str(raw.get("Labels") or "")),
            }
        )
    return rows, ""


def default_docker_probe() -> dict[str, Any]:
    if shutil.which("docker") is None:
        return {
            "cli_present": False,
            "reachable": False,
            "server_version": "",
            "running": 0,
            "benchy_running": 0,
            "containers": [],
            "truncated": False,
            "error": "docker CLI not found",
        }
    server_version = ""
    try:
        version = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if version.returncode == 0:
            server_version = version.stdout.strip().splitlines()[0] if version.stdout.strip() else ""
    except subprocess.TimeoutExpired:
        return {
            "cli_present": True,
            "reachable": False,
            "server_version": "",
            "running": 0,
            "benchy_running": 0,
            "containers": [],
            "truncated": False,
            "error": "docker version timed out",
        }
    except (OSError, subprocess.SubprocessError):
        return {
            "cli_present": True,
            "reachable": False,
            "server_version": "",
            "running": 0,
            "benchy_running": 0,
            "containers": [],
            "truncated": False,
            "error": "docker version could not run",
        }
    if not server_version:
        return {
            "cli_present": True,
            "reachable": False,
            "server_version": "",
            "running": 0,
            "benchy_running": 0,
            "containers": [],
            "truncated": False,
            "error": "Docker daemon is not reachable",
        }
    rows, error = _docker_rows()
    benchy_rows = [
        row
        for row in rows
        if any(key.startswith("benchy.") for key in row.get("labels", {}))
    ]
    return {
        "cli_present": True,
        "reachable": not error,
        "server_version": server_version,
        "running": len(rows),
        "benchy_running": len(benchy_rows),
        "containers": (benchy_rows or rows)[:20],
        "truncated": len(benchy_rows or rows) > 20,
        "error": error,
    }


def _safe_url(value: str) -> str:
    """Strip credentials/query/fragment from a configured endpoint URL."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw.split("?", 1)[0].split("#", 1)[0]
    if not parts.scheme and not parts.netloc:
        return raw.split("?", 1)[0].split("#", 1)[0]
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    if port:
        host = f"{host}:{port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def _check(
    check_id: str,
    status: str,
    detail: str,
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "id": check_id,
        "status": status,
        "detail": detail,
        "data": dict(data or {}),
    }


def _worst(statuses: list[str]) -> str:
    if "fail" in statuses:
        return "fail"
    if "warn" in statuses:
        return "warn"
    return "pass"


def _normalize_severity(value: str | None) -> set[str] | None:
    if value is None:
        return None
    wanted = {
        _SEVERITY_ALIASES.get(part.strip().lower(), "")
        for part in str(value).split(",")
        if part.strip()
    }
    wanted.discard("")
    if not wanted:
        raise ValueError(
            "severity must be one of critical, warning, info (or a comma-separated list)"
        )
    return wanted


class SystemHealthService:
    """Structured health, issues, and capacity observations.

    ``probes`` may override any of: ``version``, ``worker``, ``runtime``,
    ``host``, ``docker``, ``capacity``, ``now``. Each probe is a zero-argument
    callable returning a mapping (or a version/float for ``version``/``now``).
    """

    def __init__(
        self,
        *,
        settings: Settings,
        store: Any,
        worker: Any = None,
        groups: Any = None,
        project_id: str = "",
        probes: Optional[Mapping[str, Callable[..., Any]]] = None,
    ):
        self.settings = settings
        self.store = store
        self.worker = worker
        self.groups = groups
        self.project_id = project_id
        self._probes = dict(probes or {})

    # -- probe plumbing ---------------------------------------------------

    def _now(self) -> float:
        probe = self._probes.get("now")
        return float(probe() if probe else time.time())

    def _probe(self, name: str, default: Callable[[], Any]) -> Any:
        return self._probes.get(name, default)()

    def _worker_probe(self) -> dict[str, Any]:
        worker = self.worker
        return {
            "running": bool(worker is not None and getattr(worker, "running", False)),
            "holder_id": str(getattr(worker, "holder_id", "") or ""),
            "node_id": str(getattr(worker, "node_id", "") or ""),
            "executed": int(getattr(worker, "executed", 0) or 0),
            "cycles": int(getattr(worker, "cycles", 0) or 0),
        }

    def _runtime_probe(self) -> dict[str, Any]:
        groups = self.groups
        driver = str(getattr(groups, "driver", "") or self.settings.runtime or "process")
        isolated = bool(
            getattr(groups, "isolated", driver == "docker")
        )
        return {
            "driver": driver,
            "configured": self.settings.runtime,
            "isolated": isolated,
        }

    def _capacity_probe(self) -> dict[str, Any]:
        return dict(local_capacity())

    # -- health -----------------------------------------------------------

    def health(self, project_id: str | None = None) -> dict[str, Any]:
        project = project_id or self.project_id
        version = str(self._probe("version", lambda: __version__))
        worker = dict(self._probe("worker", self._worker_probe))
        runtime = dict(self._probe("runtime", self._runtime_probe))
        docker = dict(self._probe("docker", default_docker_probe))
        host = dict(self._probe("host", lambda: default_host_probe(self.settings)))
        active_leases = self._active_lease_count(project)
        worker["active_leases"] = active_leases

        checks: list[dict[str, Any]] = []

        checks.append(
            _check(
                "api",
                "pass",
                f"Benchy {version} is serving the API",
                {
                    "version": version,
                    "product": "benchy",
                    "pid": os.getpid(),
                },
            )
        )

        if worker["running"]:
            worker_status = "pass"
            worker_detail = (
                f"worker {worker['holder_id']} on {worker['node_id']} is running"
            )
        else:
            worker_status = "fail"
            worker_detail = "worker is not running; queued trials will not execute"
        checks.append(
            _check("worker", worker_status, worker_detail, {**worker, "active_leases": active_leases})
        )

        runtime_status = "pass"
        checks.append(
            _check(
                "runtime",
                runtime_status,
                f"runtime {runtime['driver']} (configured {runtime['configured']})",
                runtime,
            )
        )

        docker_required = str(self.settings.runtime).lower() == "docker"
        docker_optional = str(self.settings.runtime).lower() in {"auto", ""}
        if docker.get("reachable"):
            docker_status = "pass"
            docker_detail = (
                f"Docker {docker.get('server_version') or 'daemon'} reachable; "
                f"{docker.get('running', 0)} container(s) running"
            )
        elif docker_required:
            docker_status = "fail"
            docker_detail = (
                f"Docker runtime is configured but the daemon is unreachable: "
                f"{docker.get('error') or 'unknown error'}"
            )
        elif docker_optional:
            docker_status = "warn"
            docker_detail = (
                "Docker is not reachable; the auto runtime falls back to local "
                f"process mode without isolation ({docker.get('error') or 'unknown error'})"
            )
        else:
            docker_status = "pass"
            docker_detail = (
                f"{self.settings.runtime} runtime does not require Docker"
                + (f" ({docker.get('error')})" if docker.get("error") else "")
            )
        checks.append(_check("docker", docker_status, docker_detail, docker))

        host_status, host_detail = self._host_check(host)
        checks.append(_check("host", host_status, host_detail, host))

        capacity = self.capacity(project, host=host, docker=docker)
        recommendation = capacity["recommendation"]
        capacity_status = "pass" if recommendation["concurrency"] >= 1 else "fail"
        capacity_detail = recommendation["reason"]
        checks.append(
            _check(
                "capacity",
                capacity_status,
                capacity_detail,
                {
                    "total": capacity["capacity"]["total"],
                    "used": capacity["capacity"]["used"],
                    "available": capacity["capacity"]["available"],
                    "active": capacity["active"],
                    "recommendation": recommendation,
                },
            )
        )

        models = self._models_check(project)
        checks.append(
            _check("models", models["status"], models["detail"], models["data"])
        )

        benchmarks = self._benchmarks_check(project)
        checks.append(
            _check(
                "benchmarks",
                benchmarks["status"],
                benchmarks["detail"],
                benchmarks["data"],
            )
        )

        runs = self._runs_check(project, limit=50)
        checks.append(_check("runs", "pass", runs["detail"], runs["data"]))

        status = _worst([check["status"] for check in checks])
        summary = Counter(check["status"] for check in checks)
        return {
            "generated_at": self._now(),
            "ok": status != "fail",
            "status": status,
            "version": version,
            "project_id": project,
            "checks": checks,
            "summary": {
                "pass": int(summary.get("pass", 0)),
                "warn": int(summary.get("warn", 0)),
                "fail": int(summary.get("fail", 0)),
            },
        }

    def _host_check(self, host: dict[str, Any]) -> tuple[str, str]:
        memory = host.get("memory") or {}
        disk = host.get("disk") or {}
        cpu = host.get("cpu") or {}
        available_mb = int(memory.get("available_mb") or 0)
        total_mb = int(memory.get("total_mb") or 0)
        free_mb = int(disk.get("free_mb") or 0)
        load_per_cpu = float(cpu.get("load_per_cpu") or 0.0)
        warnings: list[str] = []
        failures: list[str] = []
        if total_mb and available_mb < 256:
            failures.append(f"only {available_mb} MB memory available")
        elif total_mb and available_mb < 1024:
            warnings.append(f"low available memory ({available_mb} MB)")
        if free_mb and free_mb < 256:
            failures.append(f"only {free_mb} MB disk free")
        elif free_mb and free_mb < 2048:
            warnings.append(f"low disk free ({free_mb} MB)")
        if load_per_cpu > 4.0:
            failures.append(f"load {load_per_cpu:g} per CPU")
        elif load_per_cpu > 1.5:
            warnings.append(f"high load ({load_per_cpu:g} per CPU)")
        if failures:
            return "fail", "; ".join(failures)
        if warnings:
            return "warn", "; ".join(warnings)
        return (
            "pass",
            f"{cpu.get('count', 0)} CPU, {available_mb} MB memory available, "
            f"{free_mb} MB disk free",
        )

    def _active_lease_count(self, project_id: str) -> int:
        try:
            rows = self.store.list_active_leases()
        except Exception:  # noqa: BLE001 - health must stay available
            return 0
        run_ids = {row.run_id for row in rows if getattr(row, "run_id", "")}
        if not project_id or not run_ids:
            return len(rows)
        count = 0
        for run_id in run_ids:
            try:
                if self.store.get_run(run_id).project_id == project_id:
                    count += sum(1 for row in rows if row.run_id == run_id)
            except Exception:  # noqa: BLE001
                continue
        return count

    # -- models -----------------------------------------------------------

    def _models_check(self, project_id: str) -> dict[str, Any]:
        try:
            endpoints = self.store.list_endpoints(project_id or None)
        except Exception as exc:  # noqa: BLE001 - disclose, never fail the API
            return {
                "status": "warn",
                "detail": f"model endpoints could not be read: {type(exc).__name__}",
                "data": {
                    "configured": 0,
                    "models": 0,
                    "keys_present": 0,
                    "keys_missing": 0,
                    "endpoints": [],
                },
            }
        rows: list[dict[str, Any]] = []
        missing = 0
        key_present_count = 0
        model_count = 0
        providers: dict[str, dict[str, Any]] = {}
        for endpoint in endpoints:
            key_required = bool(endpoint.api_key_ref)
            key_present = bool(
                key_required and self.settings.api_key_for(endpoint.api_key_ref)
            )
            if key_present:
                key_present_count += 1
            if key_required and not key_present:
                missing += 1
            models = list(endpoint.models)
            known = sum(
                1
                for model in models
                if bool((model.pricing or {}).get("known", False))
                or bool((endpoint.pricing or {}).get("known", False))
            )
            model_count += len(models)
            provider = providers.setdefault(
                endpoint.provider or "unknown",
                {"provider": endpoint.provider or "unknown", "endpoints": 0,
                 "models": 0, "key_present": True, "keys_missing": 0},
            )
            provider["endpoints"] += 1
            provider["models"] += len(models)
            if key_required and not key_present:
                provider["key_present"] = False
                provider["keys_missing"] += 1
            rows.append(
                {
                    "endpoint_id": endpoint.endpoint_id,
                    "label": endpoint.label,
                    "provider": endpoint.provider,
                    "base_url": _safe_url(endpoint.base_url),
                    "key_required": key_required,
                    "key_present": key_present,
                    "models_total": len(models),
                    "models_price_known": known,
                    "model_ids": [model.model_id for model in models],
                }
            )
        data = {
            "configured": len(endpoints),
            "models": model_count,
            "keys_present": key_present_count,
            "keys_missing": missing,
            "providers": sorted(providers.values(), key=lambda item: item["provider"]),
            "endpoints": rows,
        }
        if not endpoints:
            return {
                "status": "warn",
                "detail": "no model endpoints configured; add one before creating a run",
                "data": data,
            }
        if missing:
            return {
                "status": "warn",
                "detail": (
                    f"{missing} of {len(endpoints)} endpoint key reference(s) are not "
                    "present in the environment"
                ),
                "data": data,
            }
        return {
            "status": "pass",
            "detail": (
                f"{len(endpoints)} endpoint(s), {model_count} model(s); "
                "key presence checked without returning secrets"
            ),
            "data": data,
        }

    # -- benchmarks -------------------------------------------------------

    def _benchmarks_check(self, project_id: str) -> dict[str, Any]:
        healthy = broken = unknown = total = 0
        broken_rows: list[dict[str, Any]] = []
        versions = 0
        try:
            benchmarks = self.store.list_benchmarks(project_id or None)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "warn",
                "detail": f"benchmark health could not be read: {type(exc).__name__}",
                "data": {"healthy": 0, "broken": 0, "unknown": 0, "tasks": 0},
            }
        for benchmark in benchmarks:
            try:
                bmvs = self.store.list_benchmark_versions(benchmark.benchmark_id)
            except Exception:  # noqa: BLE001
                continue
            for bmv in bmvs:
                versions += 1
                try:
                    rows = self.store.task_health(bmv.benchmark_version_id)
                except Exception:  # noqa: BLE001
                    rows = {}
                for task in bmv.tasks:
                    total += 1
                    status = str(
                        (rows.get(task.task_id) or {}).get("status") or bmv.health or "unknown"
                    )
                    if status == "healthy":
                        healthy += 1
                    elif status == "broken":
                        broken += 1
                        if len(broken_rows) < 50:
                            broken_rows.append(
                                {
                                    "task_id": task.task_id,
                                    "benchmark_id": benchmark.benchmark_id,
                                    "benchmark_version_id": bmv.benchmark_version_id,
                                    "version": bmv.version,
                                    "detail": str(
                                        (rows.get(task.task_id) or {}).get("detail")
                                        or "task health gate failed"
                                    ),
                                }
                            )
                    else:
                        unknown += 1
        data = {
            "benchmarks": len(benchmarks),
            "versions": versions,
            "tasks": total,
            "healthy": healthy,
            "broken": broken,
            "unknown": unknown,
            "broken_tasks": broken_rows,
            "truncated": broken > len(broken_rows),
        }
        if broken:
            status = "warn"
            detail = f"{broken} broken task(s); they are excluded before scoring"
        elif total and unknown == total:
            status = "pass"
            detail = f"{unknown} task(s) have unknown health; run health gates before scoring"
        else:
            status = "pass"
            detail = f"{healthy} healthy, {unknown} unknown, {broken} broken task(s)"
        return {"status": status, "detail": detail, "data": data}

    # -- recent runs ------------------------------------------------------

    def _runs_check(self, project_id: str, *, limit: int = 50) -> dict[str, Any]:
        try:
            runs = self.store.list_runs(project_id=project_id or None, limit=limit)
        except Exception as exc:  # noqa: BLE001
            return {
                "status": "warn",
                "detail": f"recent runs could not be read: {type(exc).__name__}",
                "data": {"sampled": 0, "counts": {}, "recent": []},
            }
        counts = Counter(run.status.value for run in runs)
        recent = [
            {
                "run_id": run.run_id,
                "status": run.status.value,
                "created_at": run.created_at,
                "started_at": run.started_at,
                "finished_at": run.finished_at,
            }
            for run in runs[:10]
        ]
        return {
            "status": "pass",
            "detail": f"{len(runs)} recent run(s): "
            + (", ".join(f"{key} {value}" for key, value in sorted(counts.items())) or "none"),
            "data": {
                "sampled": len(runs),
                "limit": limit,
                "counts": dict(sorted(counts.items())),
                "active": sum(
                    counts.get(status.value, 0)
                    for status in (RunStatus.QUEUED, RunStatus.RUNNING, RunStatus.PAUSED)
                ),
                "recent": recent,
            },
        }

    # -- capacity ---------------------------------------------------------

    def _active_trials(self, project_id: str) -> tuple[list[tuple[Any, Any]], set[str]]:
        rows: list[tuple[Any, Any]] = []
        bmv_ids: set[str] = set()
        try:
            runs = self.store.list_runs(project_id=project_id or None, limit=1000)
        except Exception:  # noqa: BLE001
            return rows, bmv_ids
        for run in runs:
            if run.status in TERMINAL_RUN_STATES:
                continue
            try:
                trials = self.store.list_trials(run.run_id, limit=1000)
            except Exception:  # noqa: BLE001
                continue
            for trial in trials:
                if trial.state in ACTIVE_TRIAL_STATES:
                    rows.append((run, trial))
                    if trial.benchmark_version_id:
                        bmv_ids.add(trial.benchmark_version_id)
        return rows, bmv_ids

    def _task_resources(self, bmv_ids: set[str]) -> dict[tuple[str, str], dict[str, Any]]:
        resources: dict[tuple[str, str], dict[str, Any]] = {}
        for bmv_id in bmv_ids:
            try:
                bmv = self.store.get_benchmark_version(bmv_id)
            except Exception:  # noqa: BLE001
                continue
            for task in bmv.tasks:
                resources[(bmv_id, task.task_id)] = {
                    "cpus": float(task.resources.get("cpus") or DEFAULT_TASK_CPUS),
                    "memory_mb": int(
                        task.resources.get("memory_mb") or DEFAULT_TASK_MEMORY_MB
                    ),
                }
        return resources

    def _active_groups(self) -> int:
        try:
            groups = self.store.list_all_groups()
        except Exception:  # noqa: BLE001
            return 0
        return sum(1 for group in groups if not getattr(group, "destroyed_at", None))

    def capacity(
        self,
        project_id: str | None = None,
        *,
        run_id: str | None = None,
        per_task_cpus: float | None = None,
        per_task_memory_mb: int | None = None,
        requested: int | None = None,
        host: dict[str, Any] | None = None,
        docker: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        project = project_id or self.project_id
        host = dict(host or self._probe("host", lambda: default_host_probe(self.settings)))
        docker = dict(docker or self._probe("docker", default_docker_probe))
        capacity = dict(self._probe("capacity", self._capacity_probe))
        total_cpus = max(0.0, float(capacity.get("cpus") or 0.0))
        total_memory = max(0, int(capacity.get("memory_mb") or 0))
        total_containers = max(0, int(capacity.get("max_containers") or 0))
        host_available_memory = int(
            (host.get("memory") or {}).get("available_mb") or 0
        )
        if host_available_memory > 0:
            # local_capacity is a static fraction of MemTotal; live headroom is
            # lower when other host processes already hold memory.
            total_memory = min(total_memory, host_available_memory)

        active_rows, bmv_ids = self._active_trials(project)
        resources = self._task_resources(bmv_ids)
        in_use = [
            (run, trial)
            for run, trial in active_rows
            if trial.state in IN_USE_TRIAL_STATES
        ]

        run = None
        run_resources: list[dict[str, Any]] = []
        if run_id:
            try:
                run = self.store.get_run(run_id)
                bmvs = {
                    arm.benchmark_version_id
                    for arm in run.spec.arms
                }
                task_resources = self._task_resources(bmvs)
                for bmv_id in bmvs:
                    try:
                        bmv = self.store.get_benchmark_version(bmv_id)
                    except Exception:  # noqa: BLE001
                        continue
                    for task in bmv.tasks:
                        if task.task_id in run.spec.task_ids:
                            run_resources.append(
                                task_resources.get(
                                    (bmv_id, task.task_id),
                                    {
                                        "cpus": DEFAULT_TASK_CPUS,
                                        "memory_mb": DEFAULT_TASK_MEMORY_MB,
                                    },
                                )
                            )
                if requested is None:
                    requested = int(run.spec.concurrency.max_trials)
            except Exception as exc:  # noqa: BLE001 - bad run id is a client error
                raise ValueError(f"run not found for capacity: {run_id}") from exc

        def _trial_resources(row: tuple[Any, Any]) -> dict[str, Any]:
            _run, trial = row
            return resources.get(
                (trial.benchmark_version_id, trial.task_id),
                {"cpus": DEFAULT_TASK_CPUS, "memory_mb": DEFAULT_TASK_MEMORY_MB},
            )

        used_cpus = round(sum(float(_trial_resources(row)["cpus"]) for row in in_use), 3)
        used_memory = sum(int(_trial_resources(row)["memory_mb"]) for row in in_use)
        docker_containers = int(docker.get("benchy_running") or 0)
        used_containers = max(len(in_use), docker_containers)
        available_cpus = round(max(0.0, total_cpus - used_cpus), 3)
        available_memory = max(0, total_memory - used_memory)
        available_containers = max(0, total_containers - used_containers)

        requirement_rows = (
            run_resources or [_trial_resources(row) for row in in_use] or []
        )
        driver = str(getattr(self.groups, "driver", "") or self.settings.runtime)
        resource_source = "default"
        if per_task_cpus is not None or per_task_memory_mb is not None:
            req_cpus = float(per_task_cpus or DEFAULT_TASK_CPUS)
            req_memory = int(per_task_memory_mb or DEFAULT_TASK_MEMORY_MB)
            resource_source = "query"
        elif requirement_rows:
            req_cpus = max(float(item["cpus"]) for item in requirement_rows)
            req_memory = max(int(item["memory_mb"]) for item in requirement_rows)
            resource_source = "run" if run_resources else "active_trials"
        else:
            req_cpus = DEFAULT_TASK_CPUS
            req_memory = DEFAULT_TASK_MEMORY_MB

        recommendation = recommend_for_environment(
            cpu_available=available_cpus,
            memory_available_mb=available_memory,
            container_available=available_containers,
            per_task_cpus=req_cpus,
            per_task_memory_mb=req_memory,
            requested=requested,
            safe_cap=max(1, min(DEFAULT_MAX_CONCURRENCY, total_containers or 1)),
            docker_required=driver == "docker",
            docker_reachable=bool(docker.get("reachable", False)),
        )

        samples = [
            {
                "run_id": trial_run.run_id,
                "trial_id": trial.trial_id,
                "task_id": trial.task_id,
                "state": trial.state.value,
                "in_use": trial.state in IN_USE_TRIAL_STATES,
            }
            for trial_run, trial in active_rows[:20]
        ]
        return {
            "generated_at": self._now(),
            "project_id": project,
            "run_id": run_id,
            "runtime": {
                "driver": driver,
                "isolated": bool(getattr(self.groups, "isolated", False)),
            },
            "host": host,
            "capacity": {
                "source": "benchy.planner.local_capacity",
                "total": {
                    "cpus": round(total_cpus, 3),
                    "memory_mb": total_memory,
                    "containers": total_containers,
                },
                "used": {
                    "cpus": used_cpus,
                    "memory_mb": used_memory,
                    "containers": used_containers,
                },
                "available": {
                    "cpus": available_cpus,
                    "memory_mb": available_memory,
                    "containers": available_containers,
                },
                "headroom_note": (
                    "local_capacity already reserves about one CPU and 15% of RAM "
                    "for the API/worker; live MemAvailable and in-use trial "
                    "requirements are subtracted again"
                ),
            },
            "active": {
                "runs": len({run.run_id for run, _trial in active_rows}),
                "trials": len(active_rows),
                "in_use_trials": len(in_use),
                "containers": used_containers,
                "benchy_containers": docker_containers,
                "docker_containers": int(docker.get("running") or 0),
                "groups": self._active_groups(),
                "samples": samples,
            },
            "per_task": {
                "cpus": req_cpus,
                "memory_mb": req_memory,
                "source": resource_source,
            },
            "worker": {"max_workers": int(self.settings.max_workers)},
            "recommendation": recommendation.to_dict(),
        }

    # -- issues -----------------------------------------------------------

    def issues(
        self,
        project_id: str | None = None,
        *,
        severity: str | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        project = project_id or self.project_id
        wanted = _normalize_severity(severity)
        limit = max(1, min(1000, int(limit)))
        health = self.health(project)
        items: list[dict[str, Any]] = []
        seen: set[tuple[Any, ...]] = set()

        def add(item: dict[str, Any]) -> None:
            key = (
                item.get("kind"),
                item.get("code"),
                item.get("run_id"),
                item.get("trial_id"),
                item.get("task_id"),
                item.get("action_id"),
            )
            if key in seen:
                return
            seen.add(key)
            items.append(item)

        checks = {check["id"]: check for check in health.get("checks", [])}
        worker = checks.get("worker") or {}
        if worker.get("status") == "fail":
            add(
                self._issue(
                    kind="worker",
                    severity="critical",
                    code="WORKER_DOWN",
                    title="Worker is not running",
                    detail="Queued trials will not execute until the worker starts.",
                    source="health",
                    created_at=health["generated_at"],
                )
            )
        docker = checks.get("docker") or {}
        if not (docker.get("data") or {}).get("reachable", False):
            configured = str((checks.get("runtime") or {}).get("data", {}).get("configured", ""))
            severity_value = (
                "critical"
                if configured == "docker"
                else "warning"
                if configured in {"auto", ""}
                else "info"
            )
            add(
                self._issue(
                    kind="docker",
                    severity=severity_value,
                    code="DOCKER_DOWN",
                    title="Docker daemon is not reachable",
                    detail=str(docker.get("detail") or "Docker is unavailable."),
                    source="health",
                    created_at=health["generated_at"],
                )
            )
        capacity = checks.get("capacity") or {}
        capacity_data = capacity.get("data") or {}
        recommendation = capacity_data.get("recommendation") or {}
        if int(recommendation.get("concurrency") or 0) < 1:
            add(
                self._issue(
                    kind="capacity",
                    severity="critical",
                    code="CAPACITY_EXHAUSTED",
                    title="No local concurrency is available",
                    detail=str(recommendation.get("reason") or capacity.get("detail") or ""),
                    source="health",
                    created_at=health["generated_at"],
                )
            )

        benchmarks = checks.get("benchmarks") or {}
        for row in (benchmarks.get("data") or {}).get("broken_tasks") or []:
            add(
                self._issue(
                    kind="benchmark",
                    severity="warning",
                    code="BROKEN_TASK",
                    title=f"Broken task: {row.get('task_id')}",
                    detail=str(row.get("detail") or "task health gate failed"),
                    source="benchmark_health",
                    task_id=str(row.get("task_id") or ""),
                    benchmark_version_id=str(row.get("benchmark_version_id") or ""),
                    links={
                        "benchmark_health": (
                            f"/api/v1/benchmarks/{row.get('benchmark_id')}/versions/"
                            f"{row.get('version')}/health"
                        )
                    },
                    created_at=health["generated_at"],
                )
            )

        scan_limit = max(100, min(500, limit * 3))
        try:
            runs = self.store.list_runs(project_id=project or None, limit=scan_limit)
        except Exception:  # noqa: BLE001
            runs = []
        for run in runs:
            run_created_at = float(
                run.finished_at or run.started_at or run.created_at or 0.0
            )
            for excluded in (run.recovery or {}).get("preflight_exclusions") or []:
                if not isinstance(excluded, dict):
                    continue
                add(
                    self._issue(
                        kind="exclusion",
                        severity="warning",
                        code="PREFLIGHT_EXCLUDED_TASK",
                        title=f"Excluded before start: {excluded.get('task_id')}",
                        detail=str(
                            excluded.get("reason")
                            or "task was excluded during planning"
                        ),
                        source="planner",
                        run_id=run.run_id,
                        task_id=str(excluded.get("task_id") or "") or None,
                        benchmark_version_id=str(
                            excluded.get("benchmark_version_id") or ""
                        )
                        or None,
                        created_at=run_created_at,
                    )
                )
            signals = list((run.recovery or {}).get("guardian") or [])
            if not signals:
                signals = list(
                    ((run.summary or {}).get("recovery") or {}).get("guardian_signals") or []
                )
            signal_codes = {str(signal.get("code") or "") for signal in signals}

            # Mid-run Tier B signals are persisted as health.gate events before
            # finalization. Include codes the recovery digest does not already
            # carry, without duplicating the final Guardian pass.
            try:
                guardian_events = self.store.list_events(
                    run.run_id, kind="health.gate", limit=500
                )
            except Exception:  # noqa: BLE001
                guardian_events = []
            for event in guardian_events:
                data = dict(event.data or {})
                code = str(data.get("code") or "")
                if not code or code in signal_codes:
                    continue
                signal_codes.add(code)
                level = str(data.get("level") or "warn")
                level_value = {
                    "critical": "critical",
                    "warn": "warning",
                    "warning": "warning",
                    "info": "info",
                }.get(level, "warning")
                add(
                    self._issue(
                        kind="guardian_signal",
                        severity=level_value,
                        code=code,
                        title=code,
                        detail=str(data.get("detail") or ""),
                        source="guardian",
                        run_id=run.run_id,
                        task_id=str(data.get("task_id") or "") or None,
                        trial_id=event.trial_id,
                        created_at=float(event.ts or run_created_at),
                    )
                )

            for signal in signals:
                level = str(signal.get("level") or "warn")
                level_value = {
                    "critical": "critical",
                    "warn": "warning",
                    "warning": "warning",
                    "info": "info",
                }.get(level, "warning")
                add(
                    self._issue(
                        kind="guardian_signal",
                        severity=level_value,
                        code=str(signal.get("code") or "GUARDIAN_SIGNAL"),
                        title=str(signal.get("code") or "Guardian signal"),
                        detail=str(signal.get("detail") or ""),
                        source="guardian",
                        run_id=run.run_id,
                        task_id=str(signal.get("task_id") or "") or None,
                        trial_id=str(signal.get("trial_id") or "") or None,
                        created_at=float(
                            run.finished_at or run.started_at or run.created_at or 0.0
                        ),
                    )
                )

            try:
                actions = self.store.list_actions(run.run_id)
            except Exception:  # noqa: BLE001
                actions = []
            for action in actions:
                action_type = action.type.value
                action_status = action.status.value
                severity_value = ""
                code = ""
                title = ""
                if action.type is ActionType.ESCALATE:
                    severity_value = "critical"
                    code = "ESCALATION"
                    title = "Guardian escalation requires review"
                elif action.type is ActionType.PROPOSE_RECIPE_PATCH:
                    severity_value = "warning"
                    code = "PROPOSAL_REVIEW"
                    title = "Recipe patch proposal requires human review"
                elif action.type is ActionType.QUARANTINE_TASK:
                    severity_value = "warning"
                    code = "TASK_QUARANTINED"
                    title = "Task quarantined"
                elif action_status == ActionStatus.FAILED.value:
                    severity_value = "warning"
                    code = "ACTION_FAILED"
                    title = f"Guardian action failed: {action_type}"
                if not severity_value:
                    continue
                add(
                    self._issue(
                        kind="guardian_action",
                        severity=severity_value,
                        code=code,
                        title=title,
                        detail=action.reason,
                        source="guardian",
                        run_id=run.run_id,
                        task_id=action.task_id,
                        trial_id=action.trial_id,
                        action_id=action.action_id,
                        action_type=action_type,
                        created_at=action.created_at,
                    )
                )

            try:
                trials = self.store.list_trials(run.run_id, limit=1000)
            except Exception:  # noqa: BLE001
                trials = []
            unknown_calls = 0
            unknown_trials: list[Any] = []
            for trial in trials:
                if trial.excluded:
                    failure = trial.failure_class.value
                    severity_value = (
                        "critical"
                        if failure
                        in {
                            "LEASE_LOST",
                            "NODE_LOST",
                            "BUDGET_EXHAUSTED",
                            "CHECKPOINT_FAILED",
                            "INFRA_SANDBOX",
                            "INFRA_ENV",
                        }
                        else "warning"
                    )
                    reason = trial.exclude_reason
                    add(
                        self._issue(
                            kind="exclusion",
                            severity=severity_value if reason else "critical",
                            code="EXCLUDED_TRIAL" if reason else "EXCLUSION_WITHOUT_REASON",
                            title=f"Excluded: {trial.task_id}",
                            detail=reason
                            or "trial is excluded without a recorded reason",
                            source="trial",
                            run_id=run.run_id,
                            task_id=trial.task_id,
                            trial_id=trial.trial_id,
                            failure_class=failure,
                            created_at=trial.updated_at,
                        )
                    )
                calls = int(
                    (trial.verification or {})
                    .get("gateway", {})
                    .get("unknown_price_calls", 0)
                )
                if calls:
                    unknown_calls += calls
                    unknown_trials.append(trial)
            if unknown_calls and "UNKNOWN_PRICE" not in signal_codes:
                first = unknown_trials[0] if unknown_trials else None
                add(
                    self._issue(
                        kind="unknown_price",
                        severity="warning",
                        code="UNKNOWN_PRICE",
                        title="Unknown model pricing",
                        detail=(
                            f"{unknown_calls} model call(s) across {len(unknown_trials)} "
                            "trial(s) had no known price; cost is unknown, not zero"
                        ),
                        source="trial",
                        run_id=run.run_id,
                        task_id=first.task_id if first is not None else None,
                        trial_id=first.trial_id if first is not None else None,
                        failure_class=None,
                        created_at=float(
                            run.finished_at or run.started_at or run.created_at or 0.0
                        ),
                    )
                )

        all_counts = Counter(item["severity"] for item in items)
        items.sort(
            key=lambda item: (
                SEVERITY_RANK.get(item["severity"], 9),
                -float(item.get("created_at") or 0.0),
            )
        )
        filtered = [
            item for item in items if wanted is None or item["severity"] in wanted
        ]
        returned = filtered[:limit]
        return {
            "generated_at": self._now(),
            "project_id": project,
            "filters": {
                "severity": sorted(wanted) if wanted is not None else None,
                "limit": limit,
            },
            "counts": {
                "critical": int(all_counts.get("critical", 0)),
                "warning": int(all_counts.get("warning", 0)),
                "info": int(all_counts.get("info", 0)),
                "total": len(items),
            },
            "returned": len(returned),
            "truncated": len(filtered) > len(returned),
            "items": returned,
        }

    def _issue(
        self,
        *,
        kind: str,
        severity: str,
        code: str,
        title: str,
        detail: str,
        source: str,
        run_id: str | None = None,
        task_id: str | None = None,
        trial_id: str | None = None,
        action_id: str | None = None,
        action_type: str | None = None,
        benchmark_version_id: str | None = None,
        failure_class: str | None = None,
        links: dict[str, str] | None = None,
        created_at: float | None = None,
    ) -> dict[str, Any]:
        run_value = run_id or None
        task_value = task_id or None
        trial_value = trial_id or None
        action_value = action_id or None
        issue_links = {
            "run": f"/api/v1/runs/{run_value}" if run_value else None,
            "trial": (
                f"/api/v1/runs/{run_value}/trials/{trial_value}"
                if run_value and trial_value
                else None
            ),
            "task": (
                f"/api/v1/runs/{run_value}/trials?task_id={quote(str(task_value))}"
                if run_value and task_value
                else None
            ),
            "action": (
                f"/api/v1/runs/{run_value}/actions?action_id={quote(str(action_value))}"
                if run_value and action_value
                else None
            ),
        }
        issue_links.update(links or {})
        issue_id = "iss_" + short_hash(
            {
                "kind": kind,
                "code": code,
                "run_id": run_value,
                "trial_id": trial_value,
                "task_id": task_value,
                "action_id": action_value,
            }
        )
        return {
            "issue_id": issue_id,
            "kind": kind,
            "severity": severity,
            "code": code,
            "title": title,
            "detail": detail,
            "source": source,
            "run_id": run_value,
            "task_id": task_value,
            "trial_id": trial_value,
            "action_id": action_value,
            "action_type": action_type,
            "benchmark_version_id": benchmark_version_id,
            "failure_class": failure_class,
            "created_at": float(created_at or self._now()),
            "links": issue_links,
        }


__all__ = [
    "ConcurrencyRecommendation",
    "SystemHealthService",
    "default_docker_probe",
    "default_host_probe",
    "recommend_concurrency",
    "recommend_for_environment",
]
