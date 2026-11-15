"""Durable worker loop: claim, heartbeat, execute, recover, finalize.

Local mode uses one worker process (the API can host it). Work is a row in the
queue, not an in-memory future: a crash loses at most an in-flight trial, which
is requeued with `LEASE_LOST` and disclosed.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from benchy.artifacts import ArtifactStore
from benchy.config import Settings
from benchy.execution.factory import GroupManager
from benchy.executor import TrialExecutor
from benchy.hashing import now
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
    ):
        self.settings = settings
        self.store = store
        self.groups = groups
        self.executor = executor
        self.runs = runs
        self.holder_id = holder_id
        self.node_id = node_id
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._inflight: dict[str, threading.Thread] = {}
        self._guard = threading.Lock()
        self._recovered = False
        self.cycles = 0
        self.executed = 0
        self._artifacts: Optional[ArtifactStore] = None

    def _artifact_store(self) -> ArtifactStore:
        if self._artifacts is None:
            self._artifacts = ArtifactStore(self.settings)
        return self._artifacts

    # -- lifecycle --------------------------------------------------------

    def start(self) -> "Worker":
        if self._thread and self._thread.is_alive():
            return self
        self.recover()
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
        self.service_preempt_requests()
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
            thread = threading.Thread(
                target=self._run_claim, args=(claim,), name=f"benchy-trial-{claim.trial.trial_id}"
            )
            with self._guard:
                self._inflight[claim.trial.trial_id] = thread
            thread.start()
            started += 1
        self.finalize_terminal_runs()
        return started

    def _reap_threads(self) -> None:
        finished = [trial_id for trial_id, thread in self._inflight.items() if not thread.is_alive()]
        for trial_id in finished:
            self._inflight.pop(trial_id, None)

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

    def recover(self) -> dict[str, Any]:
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
                behind = trial_id in self._inflight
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
        """Process work until the queue is empty or the timeout expires."""
        deadline = time.time() + timeout_s
        self.recover()
        while time.time() < deadline:
            started = self.tick()
            with self._guard:
                inflight = len(self._inflight)
                threads = list(self._inflight.values())
            if not started and not inflight:
                # Allow a short grace period for retries to be requeued.
                pending = [
                    trial
                    for run in self.store.list_runs(limit=50)
                    for trial in self.store.list_trials(run.run_id)
                    if trial.state is TrialState.PENDING
                ]
                if not pending:
                    break
            for thread in threads:
                thread.join(timeout=0.5)
            time.sleep(0.05)
        for run in self.store.list_runs(limit=50):
            if self.store.run_terminal(run.run_id) and self.store.list_trials(run.run_id):
                self.runs.maybe_finalize(run.run_id)
