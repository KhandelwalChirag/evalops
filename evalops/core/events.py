"""Append-only event log (JSONL).

Every meaningful fact in a run is an event. The report, the automation audit,
and the resume logic are all projections of this log — the DB is the truth,
the UI is a view (design doc §3, D1).

The log is intentionally boring: one JSON object per line, monotonic sequence
numbers, flushed on write. It is the raw material of the evidence bundle.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator, Optional


@dataclass
class Event:
    seq: int
    ts: float
    run_id: str
    kind: str
    trial_id: Optional[str] = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> str:
        return json.dumps(
            {
                "seq": self.seq,
                "ts": self.ts,
                "run_id": self.run_id,
                "trial_id": self.trial_id,
                "kind": self.kind,
                "data": self.data,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            default=str,
        )

    @classmethod
    def from_json(cls, line: str) -> "Event":
        raw = json.loads(line)
        return cls(
            seq=raw["seq"],
            ts=raw["ts"],
            run_id=raw["run_id"],
            kind=raw["kind"],
            trial_id=raw.get("trial_id"),
            data=raw.get("data", {}),
        )


class EventLog:
    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        on_append: Optional[Callable[[Event], None]] = None,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._seq = 0
        self._lock = threading.Lock()
        # Durable, queryable mirror (SQLite). The JSONL write happens first and
        # is fsynced; the mirror is idempotent and may be backfilled on resume.
        self._on_append = on_append
        if self.path.exists():
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        self._seq = max(self._seq, json.loads(line)["seq"])

    def append(
        self,
        run_id: str,
        kind: str,
        data: Optional[dict[str, Any]] = None,
        trial_id: Optional[str] = None,
    ) -> Event:
        # The log is the source of truth and is written from several worker
        # threads when a suite runs tasks in parallel: sequence numbers and
        # line writes must not interleave.
        with self._lock:
            self._seq += 1
            event = Event(
                seq=self._seq,
                ts=time.time(),
                run_id=run_id,
                kind=kind,
                trial_id=trial_id,
                data=dict(data or {}),
            )
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(event.to_json() + "\n")
                f.flush()
                os.fsync(f.fileno())
            if self._on_append is not None:
                self._on_append(event)
            return event

    def read_all(self) -> list[Event]:
        with self._lock:
            events: list[Event] = []
            if not self.path.exists():
                return events
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if line:
                        events.append(Event.from_json(line))
            return events

    def __iter__(self) -> Iterator[Event]:
        return iter(self.read_all())

    def for_trial(self, trial_id: str) -> list[Event]:
        return [e for e in self.read_all() if e.trial_id == trial_id]

    def of_kind(self, kind: str) -> list[Event]:
        return [e for e in self.read_all() if e.kind == kind]

    def trial_state(self, trial_id: str) -> Optional[str]:
        """Project the current state of a trial from its events."""
        state: Optional[str] = None
        for e in self.for_trial(trial_id):
            if e.kind == "trial.state":
                state = e.data.get("to")
        return state
