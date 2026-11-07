"""Transactional run state backed by SQLite.

Why this exists
---------------
The event log is append-only evidence. It is not, by itself, a resume
mechanism: on a crash it tells you a trial said ``RUNNING`` but not which work
is safe to skip. This store keeps that operational projection in the same
directory, in one transaction per state change:

- ``runs``    one row per run (immutable config + mutable status)
- ``trials``  one row per (run, task, trial); terminal rows are the resume unit
- ``events``  an indexed copy of the event log for queries and replay
- ``checkpoints`` trial-boundary checkpoints (evidence-backed, restart source)

Design rules
------------
1. **The run config is immutable.** A resumed run must present the exact same
   config, or it is rejected rather than silently mixing measurements.
2. **Only terminal trials are skipped.** A row in ``RUNNING``/``PROVISIONING``
   at startup means the controller died mid-trial; it is marked
   ``INFRA_FAILED`` (disclosed) and re-run from a clean environment.
3. **WAL + ``synchronous=FULL``.** A local power loss must not produce a
   database that claims work which was never committed.
4. **One connection, one lock.** The orchestrator is multi-threaded (local
   workers); SQLite connections are not. The lock is deliberately coarse: state
   writes are small and never on the agent's hot path.

This is trial-boundary resume. Mid-trial workspace restore is a separate
capability and is not claimed here (see ``docs/LIMITS.md``).
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Optional

from evalops.core.models import FailureClass, TrialResult, TrialState, Verdict

TERMINAL_STATES = frozenset({TrialState.VERDICT.value, TrialState.DEAD.value})

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id       TEXT PRIMARY KEY,
    config_json  TEXT NOT NULL,
    created_at   REAL NOT NULL,
    status       TEXT NOT NULL,
    updated_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS trials (
    run_id        TEXT NOT NULL,
    task_id       TEXT NOT NULL,
    trial_index   INTEGER NOT NULL,
    state         TEXT NOT NULL,
    verdict       TEXT,
    failure_class TEXT NOT NULL DEFAULT 'NONE',
    excluded      INTEGER NOT NULL DEFAULT 0,
    exclude_reason TEXT NOT NULL DEFAULT '',
    attempts      INTEGER NOT NULL DEFAULT 0,
    cost_usd      REAL NOT NULL DEFAULT 0.0,
    duration_s    REAL NOT NULL DEFAULT 0.0,
    env_hash      TEXT NOT NULL DEFAULT '',
    patch_digest  TEXT NOT NULL DEFAULT '',
    resume_mode   TEXT NOT NULL DEFAULT 'none',
    evidence_json TEXT NOT NULL DEFAULT '{}',
    updated_at    REAL NOT NULL,
    PRIMARY KEY (run_id, task_id, trial_index)
);

CREATE TABLE IF NOT EXISTS events (
    run_id    TEXT NOT NULL,
    seq       INTEGER NOT NULL,
    ts        REAL NOT NULL,
    kind      TEXT NOT NULL,
    trial_id  TEXT,
    data_json TEXT NOT NULL,
    PRIMARY KEY (run_id, seq)
);

CREATE TABLE IF NOT EXISTS checkpoints (
    run_id       TEXT NOT NULL,
    trial_id     TEXT NOT NULL,
    attempt      INTEGER NOT NULL,
    kind         TEXT NOT NULL,
    state_json   TEXT NOT NULL,
    created_at   REAL NOT NULL,
    PRIMARY KEY (run_id, trial_id, attempt)
);

CREATE INDEX IF NOT EXISTS idx_trials_state ON trials(run_id, state);
CREATE INDEX IF NOT EXISTS idx_events_trial ON events(run_id, trial_id);
"""


class StateStoreError(RuntimeError):
    """The durable state cannot be trusted for this operation."""


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _trial_key(task_id: str, trial_index: int) -> tuple[str, int]:
    return task_id, int(trial_index)


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    config: dict[str, Any]
    created_at: float
    status: str
    updated_at: float


class RunStateStore:
    """Durable state for one run directory.

    The store is safe to open twice (the orchestrator does so on resume), but
    only one process should write a given run at a time. The CLI enforces that
    by refusing to start a live run directory without ``--resume``.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None
        )
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=FULL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=30000")
        with self._lock:
            self._conn.executescript(_SCHEMA)

    # -- lifecycle -------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "RunStateStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- runs ------------------------------------------------------------------

    def begin_run(self, run_id: str, config: dict[str, Any], *, created_at: Optional[float] = None) -> bool:
        """Insert the run if new. Returns True when this call created it.

        An existing run with a different config is a hard error: a resumed run
        must measure the same thing it measured before.
        """
        now = time.time() if created_at is None else float(created_at)
        config_json = _json(config)
        with self._lock:
            with self._conn:
                row = self._conn.execute(
                    "SELECT config_json FROM runs WHERE run_id = ?", (run_id,)
                ).fetchone()
                if row is not None:
                    if row[0] != config_json:
                        raise StateStoreError(
                            f"run {run_id!r} exists with a different config; "
                            f"a resumed run must be identical"
                        )
                    return False
                self._conn.execute(
                    "INSERT INTO runs(run_id, config_json, created_at, status, updated_at) "
                    "VALUES (?, ?, ?, 'RUNNING', ?)",
                    (run_id, config_json, now, now),
                )
        return True

    def get_run(self, run_id: str) -> Optional[RunRecord]:
        with self._lock:
            row = self._conn.execute(
                "SELECT run_id, config_json, created_at, status, updated_at "
                "FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return RunRecord(
            run_id=row[0],
            config=json.loads(row[1]),
            created_at=float(row[2]),
            status=row[3],
            updated_at=float(row[4]),
        )

    def set_status(self, run_id: str, status: str) -> None:
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "UPDATE runs SET status = ?, updated_at = ? WHERE run_id = ?",
                    (status, time.time(), run_id),
                )

    # -- events ----------------------------------------------------------------

    def append_event(self, event: Any) -> None:
        """Mirror one ``core.events.Event``. Idempotent by (run_id, seq)."""
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR IGNORE INTO events(run_id, seq, ts, kind, trial_id, data_json) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        event.run_id,
                        int(event.seq),
                        float(event.ts),
                        event.kind,
                        event.trial_id,
                        _json(event.data or {}),
                    ),
                )

    def sync_events(self, events: Iterable[Any]) -> int:
        """Backfill events written to JSONL but not mirrored before a crash.

        The event log is fsynced first, so it is allowed to be *ahead* of this
        table. Insertion is idempotent; the return value is the number of rows
        that were missing.
        """
        inserted = 0
        with self._lock:
            with self._conn:
                for event in events:
                    cur = self._conn.execute(
                        "INSERT OR IGNORE INTO events(run_id, seq, ts, kind, trial_id, data_json) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            event.run_id,
                            int(event.seq),
                            float(event.ts),
                            event.kind,
                            event.trial_id,
                            _json(event.data or {}),
                        ),
                    )
                    inserted += cur.rowcount if cur.rowcount > 0 else 0
        return inserted

    def events(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT seq, ts, kind, trial_id, data_json FROM events "
                "WHERE run_id = ? ORDER BY seq",
                (run_id,),
            ).fetchall()
        return [
            {
                "seq": row[0],
                "ts": row[1],
                "kind": row[2],
                "trial_id": row[3],
                "data": json.loads(row[4]),
            }
            for row in rows
        ]

    # -- trials ----------------------------------------------------------------

    def mark_trial_state(
        self,
        run_id: str,
        task_id: str,
        trial_index: int,
        state: TrialState | str,
        *,
        attempts: int = 0,
    ) -> None:
        """Record an in-flight transition (used by the crash audit)."""
        state_value = state.value if isinstance(state, TrialState) else str(state)
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO trials(run_id, task_id, trial_index, state, attempts, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(run_id, task_id, trial_index) DO UPDATE SET "
                    "state = excluded.state, attempts = MAX(trials.attempts, excluded.attempts), "
                    "updated_at = excluded.updated_at",
                    (run_id, task_id, int(trial_index), state_value, int(attempts), time.time()),
                )

    def save_result(self, run_id: str, result: TrialResult) -> None:
        """Persist a terminal (or excluded) trial result atomically."""
        payload = result.to_dict()
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT INTO trials("
                    "run_id, task_id, trial_index, state, verdict, failure_class, excluded, "
                    "exclude_reason, attempts, cost_usd, duration_s, env_hash, patch_digest, "
                    "resume_mode, evidence_json, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(run_id, task_id, trial_index) DO UPDATE SET "
                    "state = excluded.state, verdict = excluded.verdict, "
                    "failure_class = excluded.failure_class, excluded = excluded.excluded, "
                    "exclude_reason = excluded.exclude_reason, attempts = excluded.attempts, "
                    "cost_usd = excluded.cost_usd, duration_s = excluded.duration_s, "
                    "env_hash = excluded.env_hash, patch_digest = excluded.patch_digest, "
                    "resume_mode = excluded.resume_mode, evidence_json = excluded.evidence_json, "
                    "updated_at = excluded.updated_at",
                    (
                        run_id,
                        result.task_id,
                        int(result.trial_index),
                        result.state.value,
                        result.verdict.value if result.verdict else None,
                        result.failure_class.value,
                        1 if result.excluded else 0,
                        result.exclude_reason,
                        int(result.attempts),
                        float(result.cost_usd),
                        float(result.duration_s),
                        result.env_hash,
                        result.patch_digest,
                        result.resume_mode,
                        _json(result.evidence),
                        time.time(),
                    ),
                )

    def checkpoint_boundary(self, run_id: str, result: TrialResult) -> None:
        """Write a trial-boundary checkpoint (the reusable restart unit)."""
        state = {
            "task_id": result.task_id,
            "trial_index": result.trial_index,
            "phase": result.state.value,
            "verdict": result.verdict.value if result.verdict else None,
            "evidence": dict(result.evidence),
        }
        with self._lock:
            with self._conn:
                self._conn.execute(
                    "INSERT OR REPLACE INTO checkpoints("
                    "run_id, trial_id, attempt, kind, state_json, created_at"
                    ") VALUES (?, ?, ?, 'TRIAL_BOUNDARY', ?, ?)",
                    (
                        run_id,
                        f"{result.task_id}__t{result.trial_index}",
                        max(1, int(result.attempts)),
                        _json(state),
                        time.time(),
                    ),
                )

    def load_results(self, run_id: str) -> list[TrialResult]:
        """Return terminal results, in insertion order."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, trial_index, state, verdict, failure_class, excluded, "
                "exclude_reason, attempts, cost_usd, duration_s, env_hash, patch_digest, "
                "resume_mode, evidence_json FROM trials "
                "WHERE run_id = ? AND state IN ('VERDICT', 'DEAD') "
                "ORDER BY rowid",
                (run_id,),
            ).fetchall()
        results: list[TrialResult] = []
        for row in rows:
            results.append(
                TrialResult(
                    task_id=row[0],
                    trial_index=int(row[1]),
                    state=TrialState(row[2]),
                    verdict=Verdict(row[3]) if row[3] else None,
                    failure_class=FailureClass(row[4]),
                    excluded=bool(row[5]),
                    exclude_reason=row[6],
                    attempts=int(row[7]),
                    cost_usd=float(row[8]),
                    duration_s=float(row[9]),
                    env_hash=row[10],
                    patch_digest=row[11],
                    resume_mode=row[12],
                    evidence=json.loads(row[13] or "{}"),
                )
            )
        return results

    def completed_keys(self, run_id: str) -> set[tuple[str, int]]:
        return {_trial_key(r.task_id, r.trial_index) for r in self.load_results(run_id)}

    def total_cost(self, run_id: str) -> float:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM trials "
                "WHERE run_id = ? AND state IN ('VERDICT', 'DEAD')",
                (run_id,),
            ).fetchone()
        return float(row[0] or 0.0)

    def interrupt_in_flight(self, run_id: str, *, reason: str) -> list[tuple[str, int, str]]:
        """Mark non-terminal trials as interrupted infrastructure failures.

        They are *not* returned by ``load_results``; the orchestrator re-runs
        them from a clean environment. The returned rows let the caller close
        the event-sourced state machine too, so the event log and the SQLite
        projection cannot disagree after a restart.
        """
        now = time.time()
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, trial_index, state FROM trials "
                "WHERE run_id = ? AND state NOT IN ('VERDICT', 'DEAD')",
                (run_id,),
            ).fetchall()
            if not rows:
                return []
            with self._conn:
                for task_id, index, _state in rows:
                    self._conn.execute(
                        "UPDATE trials SET state = 'INFRA_FAILED', excluded = 0, "
                        "failure_class = 'INFRA_SANDBOX', exclude_reason = ?, updated_at = ? "
                        "WHERE run_id = ? AND task_id = ? AND trial_index = ?",
                        (reason, now, run_id, task_id, index),
                    )
        return [(row[0], int(row[1]), row[2]) for row in rows]

    def interrupted_count(self, run_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) FROM trials WHERE run_id = ? AND state = 'INFRA_FAILED'",
                (run_id,),
            ).fetchone()
        return int(row[0] or 0)

    def in_flight_trials(self, run_id: str) -> list[tuple[str, int, str]]:
        """Trials that have not reached a terminal state (crash diagnostics)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT task_id, trial_index, state FROM trials "
                "WHERE run_id = ? AND state NOT IN ('VERDICT', 'DEAD') "
                "ORDER BY task_id, trial_index",
                (run_id,),
            ).fetchall()
        return [(row[0], int(row[1]), row[2]) for row in rows]

    def checkpoints(self, run_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT trial_id, attempt, kind, state_json, created_at FROM checkpoints "
                "WHERE run_id = ? ORDER BY created_at",
                (run_id,),
            ).fetchall()
        return [
            {
                "trial_id": row[0],
                "attempt": row[1],
                "kind": row[2],
                "state": json.loads(row[3]),
                "created_at": row[4],
            }
            for row in rows
        ]
