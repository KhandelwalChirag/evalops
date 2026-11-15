"""Durable async benchmark registration and health jobs.

Registration can build task images; health runs real container/verifier gates.
Neither belongs on a request thread. A job is a persisted row (plus progress
events in the event store), so the UI can poll it or follow SSE and still see
an honest failure after a reload. The job thread is in-process in local mode;
a crash marks the job ``failed`` with ``JobInterrupted`` rather than leaving a
perpetual spinner or a fabricated healthy benchmark.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Optional

from benchy.benchmarks import register_local_suite, register_terminal_bench
from benchy.config import Settings
from benchy.execution.factory import GroupManager
from benchy.hashing import now
from benchy.health import HealthService
from benchy.store import Store
from benchy.verification import VerificationService

TERMINAL_STATUSES = {"succeeded", "failed"}


class BenchmarkJobService:
    """Start, persist, and inspect async benchmark jobs."""

    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        groups: GroupManager,
        verifier: VerificationService,
        health_service: Optional[HealthService] = None,
        image_builder: Optional[Callable[..., str]] = None,
    ):
        self.settings = settings
        self.store = store
        self.groups = groups
        self.verifier = verifier
        self.health_service = health_service or HealthService(
            settings=settings, store=store, groups=groups, verifier=verifier
        )
        # Injectable for tests (a deliberately slow/fake image build path).
        self.image_builder = image_builder
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        # A previous process cannot own a live thread; disclose that.
        self.store.fail_interrupted_benchmark_jobs()

    # -- public API -------------------------------------------------------

    def start_registration(
        self,
        *,
        project_id: str,
        name: str,
        source: str = "",
        license: str = "",
        version: str = "1.0.0",
        terminal_bench: bool = False,
        task_dirs: Optional[list[str]] = None,
        build_images: bool = True,
        image_cache: Optional[str] = None,
        image_visibility: Optional[str] = None,
        image_namespace: Optional[str] = None,
        image_build_timeout_s: Optional[int] = None,
    ) -> dict[str, Any]:
        request = {
            "project_id": project_id,
            "name": name,
            "source": source,
            "license": license,
            "version": version,
            "terminal_bench": bool(terminal_bench),
            "task_dirs": [str(item) for item in (task_dirs or [])],
            "build_images": bool(build_images),
            "image_cache": image_cache or self.settings.image_cache_policy,
            "image_visibility": image_visibility or self.settings.image_visibility,
            "image_namespace": (
                self.settings.image_namespace
                if image_namespace is None
                else image_namespace
            ),
            "image_build_timeout_s": (
                image_build_timeout_s or self.settings.image_build_timeout_s
            ),
        }
        job = self._create_job(project_id, "benchmark.register", request)
        self._spawn(job, lambda current: self._run_registration(current))
        return self.get(job["job_id"])

    def start_health(
        self,
        *,
        project_id: str,
        benchmark_version_id: str,
        repeats: int = 3,
    ) -> dict[str, Any]:
        request = {
            "project_id": project_id,
            "benchmark_version_id": benchmark_version_id,
            "repeats": max(1, min(10, int(repeats))),
        }
        job = self._create_job(project_id, "benchmark.health", request)
        self._spawn(job, lambda current: self._run_health(current))
        return self.get(job["job_id"])

    def get(self, job_id: str) -> dict[str, Any]:
        job = self.store.get_benchmark_job(job_id)
        job["terminal"] = job.get("status") in TERMINAL_STATUSES
        job["events_url"] = f"/api/v1/benchmarks/jobs/{job_id}/events"
        job["stream_url"] = f"/api/v1/benchmarks/jobs/{job_id}/stream"
        return job

    def list(
        self,
        project_id: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        return [
            {**job, "terminal": job.get("status") in TERMINAL_STATUSES}
            for job in self.store.list_benchmark_jobs(
                project_id, status=status, limit=limit
            )
        ]

    def events(self, job_id: str, *, after_seq: int = 0, limit: int = 500) -> dict[str, Any]:
        self.store.get_benchmark_job(job_id)  # 404 for an unknown job
        events = self.store.list_events(job_id, after_seq=after_seq, limit=limit)
        return {
            "items": [event.to_dict() for event in events],
            "next_cursor": str(events[-1].seq) if events else None,
            "last_seq": self.store.event_seq(job_id),
        }

    def wait(self, job_id: str, *, timeout_s: float = 60.0) -> dict[str, Any]:
        """Block until a job is terminal (used by tests and the CLI)."""
        deadline = time.time() + max(0.0, timeout_s)
        while True:
            job = self.get(job_id)
            if job["terminal"]:
                return job
            if time.time() >= deadline:
                return job
            time.sleep(0.05)

    def shutdown(self, timeout_s: float = 5.0) -> None:
        with self._lock:
            threads = list(self._threads.values())
        deadline = time.time() + max(0.0, timeout_s)
        for thread in threads:
            thread.join(timeout=max(0.0, deadline - time.time()))

    # -- job lifecycle ----------------------------------------------------

    def _create_job(
        self, project_id: str, kind: str, request: dict[str, Any]
    ) -> dict[str, Any]:
        timestamp = now()
        job: dict[str, Any] = {
            "job_id": f"bjob_{uuid.uuid4().hex[:12]}",
            "project_id": project_id,
            "kind": kind,
            "status": "queued",
            "phase": "queued",
            "message": "queued",
            "progress": {"current": 0, "total": 0, "percent": 0},
            "request": request,
            "result": None,
            "error": None,
            "active_task_id": None,
            "created_at": timestamp,
            "updated_at": timestamp,
            "started_at": None,
            "finished_at": None,
        }
        self.store.save_benchmark_job(job)
        self._event(job, "benchmark.job.phase", {"message": "queued"})
        return job

    def _spawn(
        self, job: dict[str, Any], target: Callable[[dict[str, Any]], Any]
    ) -> None:
        def run() -> None:
            try:
                self._update(
                    job,
                    status="running",
                    phase="starting",
                    message="job started",
                    started_at=now(),
                    event_kind="benchmark.job.phase",
                )
                result = target(job)
                final_message = str(job.get("message") or "job complete")
                self._update(
                    job,
                    status="succeeded",
                    phase="complete",
                    message=final_message,
                    progress={**dict(job.get("progress") or {}), "percent": 100},
                    result=result,
                    finished_at=now(),
                    event_kind="benchmark.job.done",
                )
            except Exception as exc:  # noqa: BLE001 - the job must fail honestly
                error = {
                    "type": type(exc).__name__,
                    "message": str(exc)[:4000],
                    "phase": job.get("phase") or "unknown",
                    "task_id": job.get("active_task_id"),
                }
                self._update(
                    job,
                    status="failed",
                    phase="failed",
                    message=f"{error['type']}: {error['message']}",
                    error=error,
                    finished_at=now(),
                    event_kind="benchmark.job.error",
                )

        thread = threading.Thread(
            target=run, name=f"benchy-benchmark-job-{job['job_id']}", daemon=True
        )
        with self._lock:
            self._threads[job["job_id"]] = thread
        thread.start()

    def _update(
        self,
        job: dict[str, Any],
        *,
        event_kind: str = "benchmark.job.progress",
        **changes: Any,
    ) -> dict[str, Any]:
        job.update(changes)
        job["updated_at"] = now()
        self.store.save_benchmark_job(job)
        self._event(job, event_kind, {"message": job.get("message")})
        return job

    def _event(self, job: dict[str, Any], kind: str, extra: dict[str, Any]) -> None:
        progress = dict(job.get("progress") or {})
        # Task-level gate outcomes are useful at the top level of an SSE event
        # as well as inside the progress object.
        outcome = {
            key: progress[key]
            for key in ("task_status", "task_detail", "failed_checks")
            if key in progress
        }
        self.store.append_event(
            job["job_id"],
            kind,
            {
                "job_id": job["job_id"],
                "kind": job.get("kind"),
                "status": job.get("status"),
                "phase": job.get("phase"),
                "message": job.get("message"),
                "progress": progress,
                "task_id": job.get("active_task_id"),
                "error": job.get("error"),
                **outcome,
                **extra,
            },
            # Jobs are not runs; their durable truth is the job row plus the
            # event table. Do not create a bogus run directory/JSONL mirror.
            mirror=False,
        )

    def _progress(
        self,
        job: dict[str, Any],
        *,
        phase: str,
        current: int,
        total: int,
        message: str,
        task_id: Optional[str] = None,
        extra: Optional[dict[str, Any]] = None,
    ) -> None:
        current = max(0, int(current))
        total = max(0, int(total))
        percent = int(round(100 * current / total)) if total else 0
        progress = {"current": current, "total": total, "percent": percent}
        progress.update(extra or {})
        self._update(
            job,
            phase=phase,
            message=message,
            progress=progress,
            active_task_id=task_id,
            event_kind="benchmark.job.progress",
        )

    # -- work -------------------------------------------------------------

    def _run_registration(self, job: dict[str, Any]) -> dict[str, Any]:
        request = dict(job.get("request") or {})
        if request.get("terminal_bench"):
            task_dirs = list(request.get("task_dirs") or [])
            if not task_dirs and request.get("source"):
                task_dirs = [str(request["source"])]
            total = max(1, len(task_dirs))
            self._progress(
                job,
                phase="starting",
                current=0,
                total=total,
                message=f"registering {len(task_dirs)} Terminal-Bench task(s)",
            )

            def on_build(payload: dict[str, Any]) -> None:
                images_total = int(payload.get("images_total") or 0)
                images_done = int(payload.get("images_done") or 0)
                if images_total:
                    percent = int(round(100 * images_done / images_total))
                    progress_extra = {
                        "images_done": images_done,
                        "images_total": images_total,
                        "image": payload.get("image"),
                        "image_tag": payload.get("image_tag"),
                        "cache": payload.get("cache"),
                    }
                else:
                    current = int(payload.get("current") or 0)
                    total_tasks = max(1, int(payload.get("total") or total))
                    percent = int(round(100 * current / total_tasks))
                    progress_extra = {"images_done": 0, "images_total": 0}
                self._update(
                    job,
                    phase=str(payload.get("phase") or "build"),
                    message=str(payload.get("message") or ""),
                    progress={
                        "current": images_done,
                        "total": images_total or total,
                        "percent": percent,
                        **progress_extra,
                    },
                    active_task_id=payload.get("task_id"),
                    event_kind="benchmark.job.progress",
                )

            bmv = register_terminal_bench(
                self.store,
                str(request["project_id"]),
                task_dirs,
                name=str(request["name"]),
                version=str(request.get("version") or "1.0.0"),
                build_images=bool(request.get("build_images", True)),
                license=str(request.get("license") or ""),
                image_cache=str(request.get("image_cache") or "reuse"),
                image_visibility=str(request.get("image_visibility") or "local"),
                image_namespace=str(request.get("image_namespace") or ""),
                image_build_timeout_s=int(request.get("image_build_timeout_s") or 3600),
                image_builder=self.image_builder,
                progress=on_build,
            )
        else:
            self._progress(
                job,
                phase="load",
                current=0,
                total=1,
                message="loading local suite",
            )
            bmv = register_local_suite(
                self.store,
                str(request["project_id"]),
                str(request.get("source") or ""),
                name=str(request["name"]),
                license=str(request.get("license") or "internal"),
                version=str(request.get("version") or "1.0.0"),
            )
            self._progress(
                job,
                phase="persist",
                current=1,
                total=1,
                message=f"registered {len(bmv.tasks)} task(s)",
            )

        benchmark = self.store.get_benchmark(bmv.benchmark_id)
        job["message"] = (
            f"registered {bmv.benchmark_id} @{bmv.version} "
            f"({len(bmv.tasks)} tasks, license {benchmark.license})"
        )
        return {
            "benchmark_version_id": bmv.benchmark_version_id,
            "benchmark_id": bmv.benchmark_id,
            "license": benchmark.license,
            "task_count": len(bmv.tasks),
            "benchmark": benchmark.to_dict(),
            "version": bmv.to_dict(include_tasks=False),
        }

    def _run_health(self, job: dict[str, Any]) -> dict[str, Any]:
        request = dict(job.get("request") or {})
        bmv = self.store.get_benchmark_version(str(request["benchmark_version_id"]))
        total = len(bmv.tasks)
        self._progress(
            job,
            phase="check",
            current=0,
            total=total,
            message=f"checking {total} task(s)",
        )

        def on_task(index: int, total_tasks: int, task: Any, result: Any) -> None:
            if result is None:
                self._progress(
                    job,
                    phase="check",
                    current=index - 1,
                    total=total_tasks,
                    task_id=task.task_id,
                    message=f"checking {task.task_id} ({index}/{total_tasks})",
                )
                return
            self._progress(
                job,
                phase="check",
                current=index,
                total=total_tasks,
                task_id=task.task_id,
                message=f"{task.task_id}: {result.status} — {result.detail}",
                extra={
                    "task_status": result.status,
                    "task_detail": result.detail,
                    "failed_checks": [
                        name
                        for name, check in result.checks.items()
                        if check.get("status") != "pass"
                    ],
                },
            )

        result = self.health_service.check_benchmark(
            bmv,
            repeats=int(request.get("repeats") or 3),
            on_task=on_task,
        )
        broken = list(result.get("broken") or [])
        job["message"] = (
            f"health {result['health']}: {len(broken)} broken task(s)"
            if broken
            else "health healthy: all task gates passed"
        )
        return result
