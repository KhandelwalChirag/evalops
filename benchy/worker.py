"""Durable worker loop: claim, heartbeat, execute, recover, finalize.

Local mode uses one worker process (the API can host it). Work is a row in the
queue, not an in-memory future: a crash loses at most an in-flight trial, which
is requeued with `LEASE_LOST` and disclosed.
"""

from __future__ import annotations

import os
import socket
import threading
import time
from typing import Any, Callable, Optional

from benchy import build_info
from benchy.artifacts import ArtifactStore
from benchy.config import Settings
from benchy.errors import Conflict
from benchy.execution.factory import GroupManager
from benchy.executor import TrialExecutor
from benchy.hashing import now, now_at_least
from benchy.recovery import record_exclusion
from benchy.run_service import RunService
from benchy.states import FailureClass, RunStatus, TrialState
from benchy.store import Claim, Store


class _Heartbeat:
    def __init__(self, store: Store, claim: Claim, interval_s: float):
        self.store = store
        self.claim = claim
        self.interval_s = max(0.2, interval_s)
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self.failed = False

    def start(self) -> "_Heartbeat":
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.wait(self.interval_s):
            ok = self.store.heartbeat(
                self.claim.lease.lease_id,
                self.claim.lease.fence,
                ttl_s=max(2, int(self.interval_s * 3)),
            )
            if not ok:
                self.failed = True
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)


class Worker:
    def __init__(
        self,
        *,
        settings: Settings,
        store: Store,
        groups: GroupManager,
        executor: TrialExecutor,
        runs: RunService,
        holder_id: str = "worker_local_1",
        node_id: str = "node_local_1",
        setup_runner: Optional[Callable[[str], Any]] = None,
    ):
        self.settings = settings
        self.store = store
        self.groups = groups
        self.executor = executor
        self.runs = runs
        self.holder_id = holder_id
        self.node_id = node_id
        # Identity of *this process*. One home has one worker: a second one is
        # refused at start, because two workers on one queue revoke each
        # other's live leases as "worker restarted" (LEASE_LOST, t_84f3c7ef).
        self.host = socket.gethostname() or "localhost"
        self._started_at = time.time()
        # Nanoseconds, not seconds: two Worker objects in one process (tests,
        # an embedded API) must not collide on the same key.
        self.worker_key = f"{self.host}:{os.getpid()}:{time.time_ns()}"
        self._last_registry_beat = 0.0
        # A callable that executes one claimed setup job. Durable setup jobs are
        # opt-in so a bare Worker (tests, embedded use) never grows a dependency
        # on the setup service.
        self.setup_runner = setup_runner
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        # Keyed by (trial_id, attempt), not trial id: a preempted or
        # lease-expired trial is re-claimed while its previous attempt is still
        # unwinding, and a trial-id key would hide that stale thread from
        # stop() and from the max_workers accounting.
        self._inflight: dict[tuple[str, int], threading.Thread] = {}
        self._setup_inflight: dict[str, threading.Thread] = {}
        self._guard = threading.Lock()
        self._recovered = False
        self.cycles = 0
        self.executed = 0
        self.setup_jobs_served = 0
        self._artifacts: Optional[ArtifactStore] = None

    def _artifact_store(self) -> ArtifactStore:
        if self._artifacts is None:
            self._artifacts = ArtifactStore(self.settings)
        return self._artifacts

    # -- lifecycle --------------------------------------------------------

    def _registry_ttl_s(self) -> float:
        return max(15.0, float(self.settings.heartbeat_s) * 3)

    def claim_home(self) -> None:
        """Register this process as the home's one worker, or refuse.

        Called before ``recover``: recovery revokes ACTIVE leases held under
        this worker identity, so a worker that is going to be refused must not
        run it against another live process's queue.
        """
        others = self.store.register_worker(
            worker_key=self.worker_key,
            host=self.host,
            pid=os.getpid(),
            holder_id=self.holder_id,
            build=build_info.executing_identity(),
            ttl_s=self._registry_ttl_s(),
        )
        if not others:
            self._last_registry_beat = time.time()
            return
        other = others[0]
        raise Conflict(
            "another benchy worker is executing this home: "
            f"{build_info.describe(other['build'])}, pid {other['pid']} on {other['host']} "
            f"(holder {other['holder_id']}). Two workers on one queue expire each "
            "other's live leases and report LEASE_LOST, so this process will not "
            "start a second one. Stop the other worker, or give this one its own "
            "BENCHY_HOME."
        )

    def _registry_beat(self) -> None:
        # A heartbeat row, not a hot loop: one UPDATE a second is enough for a
        # 15 s TTL and keeps the queue poll free of write amplification.
        if time.time() - self._last_registry_beat < 1.0:
            return
        self._last_registry_beat = time.time()
        try:
            self.store.heartbeat_worker(self.worker_key)
        except Exception:  # noqa: BLE001 - a heartbeat must never stop the worker
            pass

    def start(self) -> "Worker":
        if self._thread and self._thread.is_alive():
            return self
        self.claim_home()
        self.recover(fresh_process=True)
        self._thread = threading.Thread(target=self._loop, name="benchy-worker", daemon=True)
        self._thread.start()
        return self

    def stop(self, *, wait: bool = True) -> None:
        self._stop.set()
        if wait and self._thread and self._thread.is_alive():
            self._thread.join(timeout=10)
        with self._guard:
            threads = list(self._inflight.values())
        for thread in threads:
            thread.join(timeout=30)
        with self._guard:
            setup_threads = list(self._setup_inflight.values())
        for thread in setup_threads:
            thread.join(timeout=5)
        try:
            self.store.unregister_worker(self.worker_key)
        except Exception:  # noqa: BLE001 - shutdown must not raise on the registry
            pass

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - the worker must keep going
                try:
                    self.store.append_event(
                        "run_worker",
                        "worker.error",
                        {"error": type(exc).__name__, "message": str(exc)[:500]},
                    )
                except Exception:
                    pass
            self._stop.wait(self.settings.worker_poll_s)

    def tick(self) -> int:
        self.cycles += 1
        self._registry_beat()
        self.service_preempt_requests()
        self.service_setup_jobs()
        self.expire_leases()
        self.enforce_deadlines()
        started = 0
        max_workers = max(1, self.settings.max_workers)
        while not self._stop.is_set():
            with self._guard:
                self._reap_threads()
                if len(self._inflight) >= max_workers:
                    break
            claim = self.store.claim_next_trial(
                holder_id=self.holder_id,
                node_id=self.node_id,
                ttl_s=self.settings.lease_ttl_s,
            )
            if claim is None:
                break
            attempt = int(claim.attempt.attempt)
            thread = threading.Thread(
                target=self._run_claim,
                args=(claim,),
                name=f"benchy-trial-{claim.trial.trial_id}-a{attempt}",
            )
            with self._guard:
                self._inflight[(claim.trial.trial_id, attempt)] = thread
            thread.start()
            started += 1
        self.finalize_terminal_runs()
        return started

    def _reap_threads(self) -> None:
        finished = [key for key, thread in self._inflight.items() if not thread.is_alive()]
        for key in finished:
            self._inflight.pop(key, None)
        done = [job_id for job_id, thread in self._setup_inflight.items() if not thread.is_alive()]
        for job_id in done:
            self._setup_inflight.pop(job_id, None)

    # -- guided setup jobs -----------------------------------------------

    def service_setup_jobs(self) -> int:
        """Claim at most one durable setup job and run it in the background.

        One at a time is deliberate: onboarding is clone + gates heavy and a
        noisy-neighbour setup would distort the trial queue's capacity.
        """
        if self.setup_runner is None:
            return 0
        with self._guard:
            self._reap_threads()
            if self._setup_inflight:
                return 0
        ttl_s = max(5, int(self.settings.lease_ttl_s))
        job = self.store.claim_next_setup_job(holder_id=self.holder_id, ttl_s=ttl_s)
        if job is None:
            return 0
        self.store.append_event(
            f"setup-{job['session_id']}",
            "setup.job_claimed",
            {
                "job_id": job["job_id"],
                "session_id": job["session_id"],
                "attempt": job["attempt"],
                "max_attempts": job["max_attempts"],
            },
            actor={"type": "system", "id": self.holder_id},
        )
        thread = threading.Thread(
            target=self._run_setup_job,
            args=(job,),
            name=f"benchy-setup-{job['job_id']}",
            daemon=True,
        )
        with self._guard:
            self._setup_inflight[job["job_id"]] = thread
        thread.start()
        self.setup_jobs_served += 1
        return 1

    def _run_setup_job(self, job: dict[str, Any]) -> None:
        job_id = job["job_id"]
        session_id = job["session_id"]
        ttl_s = max(5, int(self.settings.lease_ttl_s))
        interval = max(
            0.5,
            min(float(self.settings.heartbeat_s or 1), max(2, ttl_s // 3)),
        )
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(interval):
                try:
                    if not self.store.heartbeat_setup_job(
                        job_id, holder_id=self.holder_id, ttl_s=ttl_s
                    ):
                        return
                except Exception:
                    return

        heartbeat = threading.Thread(
            target=beat, name=f"benchy-setup-heartbeat-{job_id}", daemon=True
        )
        heartbeat.start()
        try:
            assert self.setup_runner is not None
            self.setup_runner(job_id)
        except Exception as exc:  # noqa: BLE001 - last-resort durability
            error = {
                "code": "SETUP_START_FAILED",
                "title": "Setup start failed",
                "status": 500,
                "detail": f"{type(exc).__name__}: {exc}",
                "fields": {},
            }
            try:
                self.store.finish_setup_job(
                    job_id,
                    "failed",
                    phase="failed",
                    detail=error["detail"],
                    error=error,
                    holder_id=self.holder_id,
                )
                session = self.store.get_setup_session(session_id)
                session["status"] = "failed"
                session["error"] = {**error, "at": now()}
                session["updated_at"] = now_at_least(
                    float(session.get("updated_at") or session.get("created_at") or 0.0)
                )
                self.store.save_setup_session(session)
            except Exception:
                pass
            try:
                self.store.append_event(
                    f"setup-{session_id}",
                    "setup.job_error",
                    {"job_id": job_id, "detail": error["detail"][:800]},
                    actor={"type": "system", "id": self.holder_id},
                )
            except Exception:
                pass
        finally:
            stop.set()
            heartbeat.join(timeout=2)
            try:
                self.store.append_event(
                    f"setup-{session_id}",
                    "setup.job_finished",
                    {
                        "job_id": job_id,
                        "status": self.store.get_setup_job(job_id)["status"],
                    },
                    actor={"type": "system", "id": self.holder_id},
                )
            except Exception:
                pass

    def _run_claim(self, claim: Claim) -> None:
        trial_id = claim.trial.trial_id
        heartbeat = _Heartbeat(
            self.store,
            claim,
            interval_s=min(self.settings.heartbeat_s, max(2, self.settings.lease_ttl_s // 3)),
        ).start()
        try:
            if not self._run_started(claim.trial.run_id):
                self.store.append_event(
                    claim.trial.run_id,
                    "run.started",
                    {"worker": self.holder_id, "node_id": self.node_id},
                    node_id=self.node_id,
                )
            self.store.append_event(
                claim.trial.run_id,
                "lease.acquired",
                {
                    "lease_id": claim.lease.lease_id,
                    "fence": claim.lease.fence,
                    "attempt": claim.lease.attempt,
                    "ttl_s": self.settings.lease_ttl_s,
                },
                trial_id=trial_id,
                node_id=self.node_id,
            )
            self.executor.execute(claim)
            self.executed += 1
        except Exception as exc:  # noqa: BLE001 - executor already maps its own errors
            try:
                self.store.append_event(
                    claim.trial.run_id,
                    "worker.trial_error",
                    {"error": type(exc).__name__, "message": str(exc)[:800]},
                    trial_id=trial_id,
                )
            except Exception:
                pass
        finally:
            heartbeat.stop()
            try:
                self.store.release_lease(claim.lease.lease_id, fence=claim.lease.fence)
                self.store.append_event(
                    claim.trial.run_id,
                    "lease.released",
                    {"lease_id": claim.lease.lease_id, "fence": claim.lease.fence},
                    trial_id=trial_id,
                    node_id=self.node_id,
                )
            except Exception:
                pass
            try:
                self.runs.maybe_finalize(claim.trial.run_id)
            except Exception as exc:  # noqa: BLE001
                try:
                    self.store.append_event(
                        claim.trial.run_id,
                        "run.finalize_failed",
                        {"error": str(exc)[:800]},
                    )
                except Exception:
                    pass

    def _run_started(self, run_id: str) -> bool:
        return bool(self.store.list_events(run_id, kind="run.started", limit=1))

    # -- recovery / reaping ----------------------------------------------

    def recover(self, *, fresh_process: bool = False) -> dict[str, Any]:
        """Startup recovery: reclaim dead leases, audit every outcome, resume.

        Ordering and honesty are the contract:

        1. leases past their TTL are expired and requeued (or excluded once the
           per-run ``retries.max_infra`` budget is exhausted);
        2. active leases held by this worker identity are revoked: the process
           that held them is the process that just restarted;
        3. every trial driven to DEAD gets exclusion evidence and a
           ``trial.excluded`` event (never a silent exclusion);
        4. non-terminal runs are marked resumed and their pending trials run;
        5. terminal runs are finalized from durable state.

        Idempotent: calling it twice on the same durable state produces no new
        exclusions and no new checkpoint verdicts.
        """
        if self._recovered:
            return {"recovered": 0}
        expired = self.store.expire_leases(max_infra_retries=2)
        revoked = self.store.revoke_active_leases(
            reason="worker restarted", holder_id=self.holder_id
        )
        stale_requests = self.store.expire_preempt_requests()
        setup_outcomes = self.store.recover_setup_jobs(
            holder_id=self.holder_id if fresh_process else ""
        )
        for item in setup_outcomes:
            try:
                session = self.store.get_setup_session(item["session_id"])
                if item["outcome"] == "failed":
                    session["status"] = "failed"
                    session["error"] = {
                        "code": "SETUP_JOB_LOST",
                        "title": "Setup worker stopped",
                        "status": 500,
                        "detail": item["detail"],
                        "fields": {},
                        "at": now(),
                    }
                else:
                    session["status"] = "starting"
                session["updated_at"] = now_at_least(
                    float(session.get("updated_at") or session.get("created_at") or 0.0)
                )
                self.store.save_setup_session(session)
                self.store.append_event(
                    f"setup-{item['session_id']}",
                    f"setup.job_{item['outcome']}",
                    item,
                    actor={"type": "system", "id": self.holder_id},
                )
            except Exception:
                pass
        outcomes: dict[str, list[dict[str, Any]]] = {}
        for item in expired:
            outcomes.setdefault(item["run_id"], []).append(
                self._recovery_outcome(item, source="lease_expiry")
            )
        for item in revoked:
            outcomes.setdefault(item["run_id"], []).append(
                self._recovery_outcome(item, source="worker_restart")
            )
        # Validate checkpoints on startup (fail-closed): a stale or corrupt
        # checkpoint is rejected with an audit event and never trusted.
        resumed = 0
        checkpoint_results: dict[str, Any] = {}
        for run in self.store.list_runs(limit=200):
            try:
                from benchy.checkpointing import CheckpointManager

                manager = CheckpointManager(self.store, self._artifact_store())
                results = manager.validate_run_checkpoints(run.run_id)
                if results:
                    checkpoint_results[run.run_id] = [r.to_dict() for r in results]
            except Exception:
                pass
        for run in self.store.list_runs(limit=200):
            run_outcomes = outcomes.get(run.run_id, [])
            if run_outcomes:
                recovery = dict(run.recovery or {})
                audit = list(recovery.get("recovery_audit") or [])
                audit.extend(run_outcomes)
                recovery["recovery_audit"] = audit[-100:]
                recovery["last_recovery_at"] = now()
                self.store.set_run_recovery(run.run_id, recovery)
            # A paused run is not resumed by a worker restart. Only runs that
            # the queue can actually serve are reported as resumed.
            if run.status in {RunStatus.RUNNING, RunStatus.QUEUED}:
                trials = self.store.list_trials(run.run_id)
                pending = [
                    trial
                    for trial in trials
                    if trial.state
                    in {
                        TrialState.PENDING,
                        TrialState.PROVISIONING,
                        TrialState.READY,
                        TrialState.RUNNING,
                        TrialState.COLLECTING,
                        TrialState.VERIFYING,
                    }
                ]
                if pending:
                    resumed += 1
                    self.store.append_event(
                        run.run_id,
                        "run.resumed",
                        {
                            "reason": "worker startup recovery",
                            "pending_trials": [t.trial_id for t in pending],
                            "expired_leases": len(expired),
                            "revoked_leases": len(revoked),
                            "excluded_trials": [
                                item["trial_id"]
                                for item in run_outcomes
                                if item["outcome"] == "excluded"
                            ],
                            "requeued_trials": [
                                item["trial_id"]
                                for item in run_outcomes
                                if item["outcome"] == "requeued"
                            ],
                        },
                        actor={"type": "system", "id": self.holder_id},
                    )
            if self.store.run_terminal(run.run_id) and self.store.list_trials(run.run_id):
                self.runs.maybe_finalize(run.run_id)
        self.store.append_event(
            "run_worker",
            "worker.recovered",
            {
                "holder_id": self.holder_id,
                "node_id": self.node_id,
                "expired_leases": len(expired),
                "revoked_leases": len(revoked),
                "resumed_runs": resumed,
                "excluded_trials": [
                    item["trial_id"]
                    for items in outcomes.values()
                    for item in items
                    if item["outcome"] == "excluded"
                ],
                "requeued_trials": [
                    item["trial_id"]
                    for items in outcomes.values()
                    for item in items
                    if item["outcome"] == "requeued"
                ],
                "stale_preempt_requests": len(stale_requests),
                "setup_jobs": setup_outcomes,
                "reason": "worker startup recovery: dead leases reclaimed, "
                          "every outcome audited",
            },
            node_id=self.node_id,
            actor={"type": "system", "id": self.holder_id},
        )
        self.store.append_event(
            "run_worker",
            "node.registered",
            {
                "node_id": self.node_id,
                "kind": "local",
                "runtime": self.groups.driver,
                "isolated": self.groups.isolated,
                "capacity": self._capacity(),
            },
            node_id=self.node_id,
        )
        gc = self.groups.gc()
        result = {
            "expired_leases": len(expired),
            "revoked_leases": len(revoked),
            "resumed_runs": resumed,
            "gc_removed": gc.get("removed", 0),
            "checkpoint_validations": checkpoint_results,
            "stale_preempt_requests": len(stale_requests),
            "setup_jobs": setup_outcomes,
            "recovery_audit": outcomes,
        }
        # Mark recovery complete only after it ran end to end; a crash inside
        # recovery must be retried by the next start, not hidden.
        self._recovered = True
        return result

    def _recovery_outcome(self, item: dict[str, Any], *, source: str) -> dict[str, Any]:
        trial_id = item["trial_id"]
        run_id = item["run_id"]
        retryable = bool(item.get("retryable"))
        reason = str(item.get("exclude_reason") or item.get("reason") or "LEASE_LOST")
        outcome = "requeued" if retryable else "excluded"
        trial = self.store.get_trial(trial_id)
        state = trial.state.value
        evidence_error = ""
        if not retryable or state == "DEAD":
            if state != "DEAD":
                # Store recovery decided DEAD; keep the projection consistent.
                self.store.set_trial_state(
                    trial_id,
                    TrialState.DEAD,
                    excluded=True,
                    verdict=None,
                    failure_class=FailureClass.LEASE_LOST,
                    exclude_reason=reason,
                )
            evidence_error = self._record_exclusion(
                trial_id=trial_id,
                reason=reason,
                run_id=run_id,
                source=source,
                extra={
                    "attempts": item.get("attempts"),
                    "lease_id": item.get("lease_id"),
                },
            )
            outcome = "excluded"
        entry = {
            "ts": now(),
            "source": source,
            "cause": "LEASE_LOST",
            "trial_id": trial_id,
            "attempts": item.get("attempts"),
            "retryable": retryable,
            "outcome": outcome,
            "state": self.store.get_trial(trial_id).state.value,
            "reason": reason,
        }
        if evidence_error:
            entry["evidence_error"] = evidence_error
        return entry

    def _record_exclusion(
        self,
        *,
        trial_id: str,
        reason: str,
        run_id: str,
        source: str,
        extra: dict[str, Any] | None = None,
    ) -> str:
        """Write exclusion evidence; disclose (never swallow) a write failure."""
        try:
            record_exclusion(
                self.store,
                self._artifact_store(),
                trial_id=trial_id,
                reason=reason,
                failure_class=FailureClass.LEASE_LOST,
                run_id=run_id,
                source=source,
                extra=extra,
            )
            return ""
        except Exception as exc:  # noqa: BLE001 - the trial stays excluded, disclosed
            message = f"{type(exc).__name__}: {exc}"[:500]
            try:
                self.store.append_event(
                    run_id,
                    "recovery.exclusion_evidence_failed",
                    {
                        "trial_id": trial_id,
                        "reason": message,
                        "note": "trial is excluded with its reason and event; the "
                                "evidence blob could not be written, so the report "
                                "integrity check will fail until it is",
                    },
                    trial_id=trial_id,
                )
            except Exception:
                pass
            return message

    def _capacity(self) -> dict[str, Any]:
        from benchy.planner import local_capacity

        return local_capacity()

    def expire_leases(self) -> list[dict[str, Any]]:
        try:
            expired = self.store.expire_leases(max_infra_retries=2)
        except Exception:
            return []
        try:
            self.store.expire_preempt_requests()
        except Exception:
            pass
        for item in expired:
            self.store.append_event(
                item["run_id"],
                "lease.expired",
                {"lease_id": item["lease_id"], "retryable": item["retryable"]},
                trial_id=item["trial_id"],
            )
            if not item["retryable"]:
                reason = str(
                    item.get("exclude_reason")
                    or "LEASE_LOST after retry budget"
                )
                self._record_exclusion(
                    trial_id=item["trial_id"],
                    reason=reason,
                    run_id=item["run_id"],
                    source="lease_expiry",
                    extra={
                        "attempts": item.get("attempts"),
                        "lease_id": item.get("lease_id"),
                    },
                )
        if expired:
            try:
                self.groups.gc()
            except Exception:
                pass
        return expired

    def service_preempt_requests(self) -> int:
        """Serve cross-process preempt checkpoint requests for this node.

        A CLI process cannot reach the worker's live sandbox, so preemption is
        a durable request in the store: the worker that owns the lease captures
        the checkpoint and records the outcome before the CLI requeues. Every
        outcome is explicit (``DONE`` / ``FAILED`` / ``UNAVAILABLE``); silence
        is never a success.
        """
        try:
            pending = self.store.list_preempt_requests(
                node_id=self.node_id, state="PENDING"
            )
        except Exception:
            return 0
        served = 0
        live = self.executor.live_trials()
        for request in pending:
            if not self.store.claim_preempt_request(request["request_id"]):
                continue
            request_id = request["request_id"]
            trial_id = request["trial_id"]
            run_id = request["run_id"]
            if trial_id not in live:
                with self._guard:
                    behind = any(tid == trial_id for tid, _ in self._inflight)
                detail = (
                    "trial is still provisioning in this worker; no workspace "
                    "exists to snapshot"
                    if behind
                    else "trial is not executing in this worker"
                )
                self.store.finish_preempt_request(
                    request_id, state="UNAVAILABLE", detail=detail
                )
                self._preempt_checkpoint_event(
                    run_id, trial_id, request_id, "unavailable", detail
                )
                served += 1
                continue
            ok, checkpoint_id, detail = self.executor.checkpoint_trial_detail(trial_id)
            state = "DONE" if ok else "FAILED"
            self.store.finish_preempt_request(
                request_id, state=state, checkpoint_id=checkpoint_id, detail=detail
            )
            self._preempt_checkpoint_event(
                run_id,
                trial_id,
                request_id,
                state.lower(),
                detail,
                checkpoint_id=checkpoint_id,
            )
            served += 1
        return served

    def _preempt_checkpoint_event(
        self,
        run_id: str,
        trial_id: str,
        request_id: str,
        outcome: str,
        detail: str,
        *,
        checkpoint_id: str = "",
    ) -> None:
        payload = {
            "request_id": request_id,
            "trial_id": trial_id,
            "node_id": self.node_id,
            "outcome": outcome,
            "checkpoint_id": checkpoint_id,
            "reason": detail,
        }
        for target in (run_id, "run_worker"):
            try:
                self.store.append_event(
                    target,
                    "node.preempt_checkpoint",
                    payload,
                    trial_id=trial_id if target == run_id else None,
                    node_id=self.node_id,
                    actor={"type": "system", "id": self.holder_id},
                )
            except Exception:
                pass

    def finalize_terminal_runs(self) -> None:
        for run in self.store.list_runs(status="RUNNING", limit=50):
            if self.store.run_terminal(run.run_id):
                self.runs.maybe_finalize(run.run_id)
        for run in self.store.list_runs(status="QUEUED", limit=50):
            if self.store.run_terminal(run.run_id) and self.store.list_trials(run.run_id):
                self.runs.maybe_finalize(run.run_id)

    def enforce_deadlines(self) -> None:
        for status in ("QUEUED", "RUNNING", "PAUSED"):
            for run in self.store.list_runs(status=status, limit=50):
                try:
                    self.runs.enforce_deadline(run.run_id)
                except Exception as exc:  # noqa: BLE001
                    try:
                        self.store.append_event(
                            run.run_id,
                            "health.gate",
                            {"level": "critical", "code": "DEADLINE_ENFORCEMENT_FAILED",
                             "detail": str(exc)[:500]},
                        )
                    except Exception:
                        pass

    # -- test / CLI helpers ----------------------------------------------

    def drain(self, timeout_s: float = 60.0) -> None:
        """Process work until the queue is empty or the timeout expires.

        A drain is a short-lived worker, so it claims the home like one: a
        `benchy up` that starts mid-drain is refused instead of revoking this
        process's live leases as "worker restarted" (t_84f3c7ef).

        Raises ``Conflict`` when another worker already owns the home. It used
        to return silently, which made "a worker owns this home" look like "the
        queue is empty": ``benchy planted`` then read zero trials and answered
        ``detected=False`` — a product failure produced by a busy home. Callers
        that can wait for the owner (``demo.wait_for_run``) check ownership and
        handle this refusal; everyone else must surface it.
        """
        self.claim_home()
        was_running = self.running
        try:
            self._drain(timeout_s)
        finally:
            if not was_running:
                try:
                    self.store.unregister_worker(self.worker_key)
                except Exception:  # noqa: BLE001 - shutdown must not raise
                    pass

    def _drain(self, timeout_s: float) -> None:
        deadline = time.time() + timeout_s
        self.recover()
        while time.time() < deadline:
            started = self.tick()
            with self._guard:
                inflight = len(self._inflight) + len(self._setup_inflight)
                threads = list(self._inflight.values()) + list(self._setup_inflight.values())
            if not started and not inflight:
                # Allow a short grace period for retries to be requeued.
                pending = [
                    trial
                    for run in self.store.list_runs(limit=50)
                    for trial in self.store.list_trials(run.run_id)
                    if trial.state is TrialState.PENDING
                ]
                setup_pending = self.store.list_setup_jobs(status="queued", limit=1)
                if not pending and not setup_pending:
                    break
            for thread in threads:
                thread.join(timeout=0.5)
            time.sleep(0.05)
        for run in self.store.list_runs(limit=50):
            if self.store.run_terminal(run.run_id) and self.store.list_trials(run.run_id):
                self.runs.maybe_finalize(run.run_id)
