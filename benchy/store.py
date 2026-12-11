"""Durable local state: SQLite (WAL) + a content-addressed artifact store.

The event table is the truth for a run. Trials, leases, and projections are
operational tables in the same transaction domain so a crash cannot claim work
that was never committed. A per-run JSONL mirror is written for portable
evidence and offline replay.

Local mode uses one writer (``BEGIN IMMEDIATE``); the repository layer is the
only place SQL lives.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

from benchy.config import Settings
from benchy.costing import resolve_pricing
from benchy.domain import (
    Action,
    AgentRun,
    Artifact,
    AssistantIncident,
    Attempt,
    Benchmark,
    BenchmarkVersion,
    Checkpoint,
    Event,
    HarnessRecord,
    Lease,
    ModelEndpoint,
    ModelRef,
    Project,
    Proposal,
    Run,
    RunPlan,
    RunSpec,
    SandboxGroupRecord,
    SourceRepo,
    TaskDef,
    Trial,
)
from benchy.errors import Conflict, NotFound
from benchy.gate_diagnostics import classify_gate_report
from benchy.hashing import canonical_json, now, sha256_json
from benchy.states import LeaseStatus, ManifestStatus, RunStatus, TrialState

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS projects (
  project_id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  created_at REAL NOT NULL,
  settings_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sources (
  source_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  repo_url TEXT NOT NULL,
  commit_sha TEXT NOT NULL,
  subdir TEXT NOT NULL DEFAULT '.',
  license TEXT NOT NULL DEFAULT '',
  tree_hash TEXT NOT NULL DEFAULT '',
  local_path TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS harnesses (
  manifest_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  source_id TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  name TEXT NOT NULL,
  version TEXT NOT NULL,
  content_hash TEXT NOT NULL DEFAULT '',
  manifest_json TEXT NOT NULL,
  gate_report_json TEXT,
  confidence REAL NOT NULL DEFAULT 0,
  unresolved_json TEXT NOT NULL DEFAULT '[]',
  report_md TEXT NOT NULL DEFAULT '',
  engine TEXT NOT NULL DEFAULT 'process',
  unsupported_reason TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  frozen_at REAL
);
CREATE INDEX IF NOT EXISTS idx_harnesses_project ON harnesses(project_id, status);

-- Every gate run ever recorded for a manifest, including re-probes. The
-- `harnesses` row is the record of record (and is what a run reads), so a
-- re-gate appends here instead of rewriting that row.
CREATE TABLE IF NOT EXISTS harness_gate_attempts (
  attempt_id TEXT PRIMARY KEY,
  manifest_id TEXT NOT NULL,
  content_hash TEXT NOT NULL DEFAULT '',
  status TEXT NOT NULL,
  verdict TEXT NOT NULL DEFAULT '',
  failure_class TEXT NOT NULL DEFAULT '',
  report_json TEXT,
  attempted_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_harness_gate_attempts_manifest
  ON harness_gate_attempts(manifest_id, attempted_at);

CREATE TABLE IF NOT EXISTS benchmarks (
  benchmark_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  name TEXT NOT NULL,
  version TEXT NOT NULL,
  source TEXT NOT NULL,
  license TEXT NOT NULL,
  description TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS benchmark_versions (
  benchmark_version_id TEXT PRIMARY KEY,
  benchmark_id TEXT NOT NULL,
  version TEXT NOT NULL,
  digest TEXT NOT NULL,
  verifier_mode TEXT NOT NULL,
  requirements_json TEXT NOT NULL DEFAULT '{}',
  provenance_json TEXT NOT NULL DEFAULT '{}',
  health TEXT NOT NULL DEFAULT 'unknown',
  created_at REAL NOT NULL,
  UNIQUE(benchmark_id, digest)
);

CREATE TABLE IF NOT EXISTS tasks (
  benchmark_version_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  instruction TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  fingerprint TEXT NOT NULL,
  PRIMARY KEY (benchmark_version_id, task_id)
);

CREATE TABLE IF NOT EXISTS task_secrets (
  benchmark_version_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  secrets_json TEXT NOT NULL,
  PRIMARY KEY (benchmark_version_id, task_id)
);

CREATE TABLE IF NOT EXISTS task_health (
  benchmark_version_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  status TEXT NOT NULL,
  detail TEXT NOT NULL DEFAULT '',
  report_json TEXT NOT NULL DEFAULT '{}',
  checked_at REAL NOT NULL,
  PRIMARY KEY (benchmark_version_id, task_id)
);

CREATE TABLE IF NOT EXISTS benchmark_jobs (
  job_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  job_json TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_benchmark_jobs_project
  ON benchmark_jobs(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_benchmark_jobs_status
  ON benchmark_jobs(status, created_at);

CREATE TABLE IF NOT EXISTS endpoints (
  endpoint_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  provider TEXT NOT NULL,
  base_url TEXT NOT NULL,
  api_key_ref TEXT NOT NULL DEFAULT '',
  label TEXT NOT NULL,
  models_json TEXT NOT NULL DEFAULT '[]',
  pricing_json TEXT NOT NULL DEFAULT '{}',
  rate_limits_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  status TEXT NOT NULL,
  spec_json TEXT NOT NULL,
  spec_hash TEXT NOT NULL,
  plan_json TEXT,
  summary_json TEXT NOT NULL DEFAULT '{}',
  recovery_json TEXT NOT NULL DEFAULT '{}',
  report_json TEXT,
  report_md TEXT NOT NULL DEFAULT '',
  report_html TEXT NOT NULL DEFAULT '',
  labels_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_runs_status ON runs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_runs_project ON runs(project_id, created_at);

CREATE TABLE IF NOT EXISTS trials (
  trial_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  task_id TEXT NOT NULL,
  model_id TEXT NOT NULL,
  trial_index INTEGER NOT NULL,
  benchmark_version_id TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL,
  verdict TEXT,
  failure_class TEXT NOT NULL DEFAULT 'NONE',
  excluded INTEGER NOT NULL DEFAULT 0,
  exclude_reason TEXT NOT NULL DEFAULT '',
  attempts INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  duration_s REAL NOT NULL DEFAULT 0,
  env_digest TEXT NOT NULL DEFAULT '',
  manifest_hash TEXT NOT NULL DEFAULT '',
  evidence_json TEXT NOT NULL DEFAULT '{}',
  verification_json TEXT NOT NULL DEFAULT '{}',
  lease_fence INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  UNIQUE(run_id, task_id, model_id, benchmark_version_id, trial_index)
);
CREATE INDEX IF NOT EXISTS idx_trials_run ON trials(run_id, state);
CREATE INDEX IF NOT EXISTS idx_trials_queue ON trials(state, created_at);

CREATE TABLE IF NOT EXISTS attempts (
  attempt_id TEXT PRIMARY KEY,
  trial_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  state TEXT NOT NULL,
  failure_class TEXT NOT NULL DEFAULT 'NONE',
  reason TEXT NOT NULL DEFAULT '',
  started_at REAL NOT NULL,
  finished_at REAL,
  idempotency_key TEXT NOT NULL,
  UNIQUE(trial_id, attempt)
);

CREATE TABLE IF NOT EXISTS leases (
  lease_id TEXT PRIMARY KEY,
  trial_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  node_id TEXT NOT NULL,
  group_id TEXT NOT NULL,
  holder_id TEXT NOT NULL,
  fence INTEGER NOT NULL,
  attempt INTEGER NOT NULL,
  acquired_at REAL NOT NULL,
  heartbeat_at REAL NOT NULL,
  expires_at REAL NOT NULL,
  status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_leases_active ON leases(status, expires_at);
CREATE INDEX IF NOT EXISTS idx_leases_trial ON leases(trial_id, status);

CREATE TABLE IF NOT EXISTS events (
  run_id TEXT NOT NULL,
  seq INTEGER NOT NULL,
  event_id TEXT NOT NULL,
  ts REAL NOT NULL,
  kind TEXT NOT NULL,
  trial_id TEXT,
  node_id TEXT,
  actor_json TEXT NOT NULL DEFAULT '{}',
  data_json TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (run_id, seq)
);
CREATE INDEX IF NOT EXISTS idx_events_kind ON events(run_id, kind, seq);
CREATE INDEX IF NOT EXISTS idx_events_trial ON events(run_id, trial_id, seq);

CREATE TABLE IF NOT EXISTS actions (
  action_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  trial_id TEXT,
  task_id TEXT,
  type TEXT NOT NULL,
  actor_json TEXT NOT NULL,
  reason TEXT NOT NULL,
  payload_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL,
  result_json TEXT,
  evidence_refs_json TEXT NOT NULL DEFAULT '[]',
  episode_id TEXT NOT NULL DEFAULT '',
  idempotency_key TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_actions_run ON actions(run_id, created_at);

CREATE TABLE IF NOT EXISTS checkpoints (
  checkpoint_id TEXT PRIMARY KEY,
  trial_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  env_digest TEXT NOT NULL DEFAULT '',
  manifest_hash TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  state_json TEXT NOT NULL DEFAULT '{}',
  workspace_json TEXT NOT NULL DEFAULT '{}',
  resume_mode TEXT NOT NULL DEFAULT 'none',
  created_at REAL NOT NULL,
  seq INTEGER NOT NULL DEFAULT 0
);
-- idx_checkpoints_seq is created by Store._migrate_checkpoint_sequence() after
-- the legacy-DB ALTER TABLE: on a pre-seq database the column does not exist
-- yet when this schema script runs.

CREATE TABLE IF NOT EXISTS artifacts (
  sha256 TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  size INTEGER NOT NULL,
  media_type TEXT NOT NULL DEFAULT 'application/octet-stream',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS run_artifacts (
  run_id TEXT NOT NULL,
  sha256 TEXT NOT NULL,
  name TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'artifact',
  PRIMARY KEY (run_id, sha256, name)
);
CREATE INDEX IF NOT EXISTS idx_run_artifacts ON run_artifacts(run_id, name);

CREATE TABLE IF NOT EXISTS sandbox_groups (
  group_id TEXT PRIMARY KEY,
  run_id TEXT NOT NULL,
  trial_id TEXT NOT NULL,
  recipe_id TEXT NOT NULL DEFAULT '',
  node_id TEXT NOT NULL DEFAULT '',
  purpose TEXT NOT NULL DEFAULT 'agent',
  state TEXT NOT NULL,
  driver TEXT NOT NULL DEFAULT '',
  stats_json TEXT NOT NULL DEFAULT '{}',
  created_at REAL NOT NULL,
  destroyed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_groups_run ON sandbox_groups(run_id);

CREATE TABLE IF NOT EXISTS idempotency (
  key TEXT NOT NULL,
  scope TEXT NOT NULL,
  request_hash TEXT NOT NULL,
  response_json TEXT NOT NULL,
  status_code INTEGER NOT NULL DEFAULT 200,
  created_at REAL NOT NULL,
  PRIMARY KEY(key, scope)
);

CREATE TABLE IF NOT EXISTS agent_runs (
  agent_run_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  status TEXT NOT NULL,
  spec_name TEXT NOT NULL DEFAULT '',
  spec_version TEXT NOT NULL DEFAULT '1.0.0',
  model TEXT NOT NULL DEFAULT '',
  steps_json TEXT NOT NULL DEFAULT '[]',
  prompt_tokens INTEGER NOT NULL DEFAULT 0,
  completion_tokens INTEGER NOT NULL DEFAULT 0,
  cost_usd REAL NOT NULL DEFAULT 0,
  proposal_id TEXT,
  trace_sha TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  finished_at REAL
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_project ON agent_runs(project_id, created_at);

CREATE TABLE IF NOT EXISTS proposals (
  proposal_id TEXT PRIMARY KEY,
  agent_run_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL,
  confidence REAL NOT NULL DEFAULT 0,
  evidence_json TEXT NOT NULL DEFAULT '[]',
  unresolved_json TEXT NOT NULL DEFAULT '[]',
  status TEXT NOT NULL DEFAULT 'PROPOSED',
  idempotency_key TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS assistant_incidents (
  incident_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  trial_id TEXT,
  task_id TEXT,
  status TEXT NOT NULL,
  mode TEXT NOT NULL,
  request_json TEXT NOT NULL DEFAULT '{}',
  assistant_json TEXT NOT NULL DEFAULT '{}',
  context_json TEXT NOT NULL DEFAULT '{}',
  context_summary_json TEXT NOT NULL DEFAULT '{}',
  diagnosis_json TEXT NOT NULL DEFAULT '{}',
  filtered_actions_json TEXT NOT NULL DEFAULT '[]',
  agent_run_id TEXT NOT NULL DEFAULT '',
  trace_sha TEXT NOT NULL DEFAULT '',
  error TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_assistant_incidents_project
  ON assistant_incidents(project_id, created_at);
CREATE INDEX IF NOT EXISTS idx_assistant_incidents_run
  ON assistant_incidents(run_id, created_at);

CREATE TABLE IF NOT EXISTS settings_kv (
  key TEXT PRIMARY KEY,
  value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS setup_sessions (
  session_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  request_json TEXT NOT NULL,
  selection_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT NOT NULL DEFAULT '{}',
  error_json TEXT NOT NULL DEFAULT '{}',
  source_id TEXT NOT NULL DEFAULT '',
  harness_manifest_id TEXT NOT NULL DEFAULT '',
  agent_run_id TEXT NOT NULL DEFAULT '',
  run_id TEXT NOT NULL DEFAULT '',
  start_key TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_setup_sessions_project
  ON setup_sessions(project_id, created_at);

-- Durable guided-setup jobs. A start request enqueues one row and returns;
-- the worker claims it with a lease so onboarding survives a client disconnect
-- or an API restart. At most one active job exists per session (partial unique
-- index), which is what makes duplicate starts idempotent across processes.
CREATE TABLE IF NOT EXISTS setup_jobs (
  job_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  status TEXT NOT NULL,
  phase TEXT NOT NULL DEFAULT 'queued',
  phase_detail TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  attempt INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 2,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  cancel_reason TEXT NOT NULL DEFAULT '',
  holder_id TEXT NOT NULL DEFAULT '',
  lease_expires_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  error_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT NOT NULL DEFAULT '{}',
  phases_json TEXT NOT NULL DEFAULT '[]',
  seq INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_setup_jobs_status
  ON setup_jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_setup_jobs_session
  ON setup_jobs(session_id, created_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_setup_jobs_active
  ON setup_jobs(session_id) WHERE status IN ('queued', 'running');
-- idx_setup_jobs_seq is created by Store._migrate_setup_job_sequence() after the
-- legacy-DB ALTER TABLE: on a pre-seq database the column does not exist yet
-- when this schema script runs.

-- Deleting a setup session is idempotent: the row is removed (and its jobs
-- cascade), while this tombstone keeps the audit answer for a repeated
-- DELETE. It is not a soft-deleted session and is never listed.
CREATE TABLE IF NOT EXISTS setup_session_deletions (
  session_id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  deleted_at REAL NOT NULL,
  actor_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS nodes (
  node_id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  endpoint TEXT NOT NULL DEFAULT '',
  labels_json TEXT NOT NULL DEFAULT '{}',
  capacity_json TEXT NOT NULL DEFAULT '{}',
  allocatable_json TEXT NOT NULL DEFAULT '{}',
  status TEXT NOT NULL,
  last_heartbeat REAL NOT NULL,
  agent_version TEXT NOT NULL DEFAULT '1',
  cost_per_hour_usd REAL NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS node_placements (
  placement_id TEXT PRIMARY KEY,
  node_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  trial_id TEXT NOT NULL,
  resources_json TEXT NOT NULL DEFAULT '{}',
  reserved_at REAL NOT NULL,
  released_at REAL,
  status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_node_placements_node ON node_placements(node_id, status);
CREATE INDEX IF NOT EXISTS idx_node_placements_run ON node_placements(run_id);

-- One home (one SQLite database) may be executed by ONE worker process.
-- A second `benchy up` used to start happily against the same ~/.benchy and,
-- on its own startup, revoke the first worker's live leases as
-- "worker restarted" — a measurement corruption that reads as LEASE_LOST
-- (t_84f3c7ef). The row carries the worker's build identity so a caller can
-- also refuse to submit work that a different build would execute.
CREATE TABLE IF NOT EXISTS workers (
  worker_key TEXT PRIMARY KEY,
  host TEXT NOT NULL,
  pid INTEGER NOT NULL,
  holder_id TEXT NOT NULL,
  build_json TEXT NOT NULL DEFAULT '{}',
  started_at REAL NOT NULL,
  heartbeat_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_workers_heartbeat ON workers(heartbeat_at);

-- Cross-process checkpoint handshake for node preemption (issue #24).
-- A CLI process cannot reach the worker's live sandbox, so it asks the worker
-- that owns the lease to capture the checkpoint and waits for an outcome.
CREATE TABLE IF NOT EXISTS preempt_requests (
  request_id TEXT PRIMARY KEY,
  node_id TEXT NOT NULL,
  trial_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  reason TEXT NOT NULL DEFAULT '',
  state TEXT NOT NULL,
  requested_by TEXT NOT NULL DEFAULT '',
  checkpoint_id TEXT NOT NULL DEFAULT '',
  detail TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  expires_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_preempt_requests_state
  ON preempt_requests(state, node_id, created_at);
"""


@dataclass
class Claim:
    trial: Trial
    lease: Lease
    attempt: Attempt


def _pid_alive(pid: int) -> bool:
    """Best-effort liveness for a worker row's pid (POSIX only).

    On Windows this returns True: the check exists to free a home promptly after
    SIGKILL, and the heartbeat TTL is the fallback everywhere else.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


class Store:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.ensure()
        self.path = settings.db_path
        self._lock = threading.RLock()
        self._change = threading.Condition(self._lock)
        self._conn = sqlite3.connect(
            str(self.path), timeout=30.0, check_same_thread=False, isolation_level=None
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=30000")
        self._conn.executescript(_SCHEMA)
        self._migrate_checkpoint_sequence()
        self._migrate_setup_job_sequence()
        # Artifact blobs are written by the bundle/evidence service, but the
        # index lives here so every reference is queryable.
        self.settings.artifacts_dir.mkdir(parents=True, exist_ok=True)

    # -- plumbing ---------------------------------------------------------

    def _migrate_checkpoint_sequence(self) -> None:
        """Backfill the checkpoint write-order column on pre-`seq` databases.

        Before `seq`, insertion order was only recoverable from `rowid`, which
        is exactly the order `created_at` was meant to express. Idempotent, and
        atomic: a crash between the ALTER and the backfill cannot leave a
        half-migrated table behind.
        """
        with self._tx() as c:
            columns = {
                row["name"] for row in c.execute("PRAGMA table_info(checkpoints)")
            }
            if "seq" not in columns:
                c.execute(
                    "ALTER TABLE checkpoints ADD COLUMN seq INTEGER NOT NULL DEFAULT 0"
                )
                c.execute("UPDATE checkpoints SET seq = rowid")
            # Safe to enforce only now: a legacy table had no seq column when
            # _SCHEMA ran, and the backfill above gives every row a unique value.
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_checkpoints_seq "
                "ON checkpoints(seq)"
            )

    def _migrate_setup_job_sequence(self) -> None:
        """Backfill the setup-job write-order column on pre-``seq`` databases.

        ``get_setup_job_for_session`` orders by ``seq``, not ``created_at``:
        the wall clock can step backwards between a cancel and its retry. A
        legacy table has no ``seq`` column, and every row reads back as 0 until
        backfilled, so this must run before the unique index exists. ``rowid``
        *is* the historical insertion order, which is what the column records.

        Atomic and idempotent, like ``_migrate_checkpoint_sequence``: the ALTER
        and the backfill commit together, so a crash cannot leave a table whose
        ``seq`` column exists but is all zeros. A database already in that state
        is repaired instead of failing on ``idx_setup_jobs_seq`` -- the failure
        mode of the first cut of this migration. ``seq`` legitimately starts at
        1, so any row still at 0 was never backfilled; it is numbered above the
        current maximum in ``rowid`` order, which keeps the repair unique and
        puts rows written by a pre-``seq`` binary after the rows it followed.
        """
        with self._tx() as c:
            columns = {
                row["name"] for row in c.execute("PRAGMA table_info(setup_jobs)")
            }
            if "seq" not in columns:
                c.execute(
                    "ALTER TABLE setup_jobs ADD COLUMN seq INTEGER NOT NULL DEFAULT 0"
                )
                backfill = True
            else:
                backfill = (
                    c.execute(
                        "SELECT 1 FROM setup_jobs WHERE seq = 0 LIMIT 1"
                    ).fetchone()
                    is not None
                )
            if backfill:
                max_seq = c.execute(
                    "SELECT COALESCE(MAX(seq), 0) FROM setup_jobs"
                ).fetchone()[0]
                c.executemany(
                    "UPDATE setup_jobs SET seq = ? WHERE job_id = ?",
                    [
                        (max_seq + offset, row["job_id"])
                        for offset, row in enumerate(
                            c.execute(
                                "SELECT job_id FROM setup_jobs "
                                "WHERE seq = 0 ORDER BY rowid"
                            ).fetchall(),
                            start=1,
                        )
                    ],
                )
            # Safe to enforce only now: a legacy table had no seq column when
            # _SCHEMA ran, and the backfill above gives every row a unique value.
            c.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_setup_jobs_seq "
                "ON setup_jobs(seq)"
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def _one(self, sql: str, params: Iterable[Any] = ()) -> Optional[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    # -- projects ---------------------------------------------------------

    def create_project(self, name: str) -> Project:
        project = Project.create(name)
        with self._tx() as c:
            c.execute(
                "INSERT INTO projects(project_id,name,created_at,settings_json) VALUES(?,?,?,?)",
                (project.project_id, project.name, project.created_at, canonical_json(project.settings)),
            )
        return project

    def get_project(self, project_id: str) -> Project:
        row = self._one("SELECT * FROM projects WHERE project_id=?", (project_id,))
        if row is None:
            raise NotFound(f"project not found: {project_id}")
        return Project(
            project_id=row["project_id"],
            name=row["name"],
            created_at=row["created_at"],
            settings=json.loads(row["settings_json"] or "{}"),
        )

    def list_projects(self) -> list[Project]:
        return [
            Project(
                project_id=r["project_id"],
                name=r["name"],
                created_at=r["created_at"],
                settings=json.loads(r["settings_json"] or "{}"),
            )
            for r in self._all("SELECT * FROM projects ORDER BY created_at")
        ]

    def default_project(self) -> Project:
        projects = self.list_projects()
        if projects:
            return projects[0]
        return self.create_project("default")

    # -- sources ----------------------------------------------------------

    def save_source(self, source: SourceRepo) -> SourceRepo:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO sources(source_id,project_id,repo_url,commit_sha,subdir,"
                "license,tree_hash,local_path,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    source.source_id,
                    source.project_id,
                    source.repo_url,
                    source.commit,
                    source.subdir,
                    source.license,
                    source.tree_hash,
                    source.local_path,
                    source.created_at,
                ),
            )
        return source

    def get_source(self, source_id: str) -> SourceRepo:
        row = self._one("SELECT * FROM sources WHERE source_id=?", (source_id,))
        if row is None:
            raise NotFound(f"source not found: {source_id}")
        return SourceRepo(
            source_id=row["source_id"],
            project_id=row["project_id"],
            repo_url=row["repo_url"],
            commit=row["commit_sha"],
            subdir=row["subdir"],
            license=row["license"],
            tree_hash=row["tree_hash"],
            local_path=row["local_path"],
            created_at=row["created_at"],
        )

    def list_sources(self, project_id: str) -> list[SourceRepo]:
        return [
            SourceRepo(
                source_id=r["source_id"],
                project_id=r["project_id"],
                repo_url=r["repo_url"],
                commit=r["commit_sha"],
                subdir=r["subdir"],
                license=r["license"],
                tree_hash=r["tree_hash"],
                local_path=r["local_path"],
                created_at=r["created_at"],
            )
            for r in self._all(
                "SELECT * FROM sources WHERE project_id=? ORDER BY created_at DESC", (project_id,)
            )
        ]

    # -- harnesses --------------------------------------------------------

    def save_harness(self, harness: HarnessRecord) -> HarnessRecord:
        """Persist a harness record, appending the gate attempt it carries.

        A gate re-run on the same manifest content is a new *attempt*, not a new
        record. ``manifest_id`` is derived from the content hash, so a same-id
        write is the same manifest by construction, and a failed re-probe must
        not downgrade a ``GATED``/``FROZEN`` row or rewrite the ``created_at``
        and ``gate_report_json`` that a run bound to that hash was measured
        under. An edited manifest has a different content hash and still
        replaces the row.
        """
        with self._tx() as c:
            stored = c.execute(
                "SELECT * FROM harnesses WHERE manifest_id=?", (harness.manifest_id,)
            ).fetchone()
            self._record_harness_gate_attempt(c, harness)
            if stored is not None and self._harness_is_sealed(stored, harness):
                return self._harness_row(stored)
            c.execute(
                "INSERT OR REPLACE INTO harnesses(manifest_id,project_id,source_id,status,name,version,"
                "content_hash,manifest_json,gate_report_json,confidence,unresolved_json,report_md,"
                "engine,unsupported_reason,created_at,frozen_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    harness.manifest_id,
                    harness.project_id,
                    harness.source_id,
                    harness.status.value,
                    harness.name,
                    harness.version,
                    harness.content_hash,
                    canonical_json(harness.manifest),
                    canonical_json(harness.gate_report) if harness.gate_report else None,
                    harness.confidence,
                    canonical_json(harness.unresolved),
                    harness.report_md,
                    harness.engine,
                    harness.unsupported_reason,
                    harness.created_at,
                    harness.frozen_at,
                ),
            )
        return harness

    # A row in one of these states is the record a past run was measured under.
    _HARNESS_SEALED: tuple[ManifestStatus, ...] = (
        ManifestStatus.GATED,
        ManifestStatus.FROZEN,
    )

    @classmethod
    def _harness_is_sealed(cls, stored: sqlite3.Row, incoming: HarnessRecord) -> bool:
        """True when the stored row must survive this write untouched."""
        if not stored["content_hash"] or incoming.content_hash != stored["content_hash"]:
            return False  # edited content under the same id may replace the row
        status = ManifestStatus(stored["status"])
        if status is ManifestStatus.FROZEN:
            return True  # frozen is immutable
        if status is ManifestStatus.GATED:
            # GATED -> FROZEN is the one legitimate forward transition.
            return incoming.status is not ManifestStatus.FROZEN
        # An infra-only attempt is not evidence about the manifest, so it must
        # not turn a rejected manifest into a merely proposed one either.
        return (
            status is ManifestStatus.REJECTED
            and incoming.status is ManifestStatus.PROPOSED
        )

    @staticmethod
    def _record_harness_gate_attempt(
        c: sqlite3.Connection, harness: HarnessRecord
    ) -> None:
        """Append the gate attempt this record carries; idempotent per gate run.

        The key is the gate run's own timestamp, so a save that merely
        re-persists an existing report (a freeze, a retried write) does not
        invent a second attempt, while a re-probe always gets its own row. The
        first row wins: it is the one that records what that run concluded.
        """
        report = harness.gate_report or {}
        attempted_at = float(report.get("created_at") or 0.0)
        if not attempted_at:
            return
        verdict = str(report.get("verdict") or "")
        failure_class = "" if verdict == "pass" else classify_gate_report(report)
        attempt_id = "gatt_" + sha256_json(
            {"manifest_id": harness.manifest_id, "attempted_at": attempted_at}
        )[:16]
        c.execute(
            "INSERT OR IGNORE INTO harness_gate_attempts(attempt_id,manifest_id,content_hash,"
            "status,verdict,failure_class,report_json,attempted_at) VALUES(?,?,?,?,?,?,?,?)",
            (
                attempt_id,
                harness.manifest_id,
                harness.content_hash,
                harness.status.value,
                verdict,
                failure_class,
                canonical_json(report),
                attempted_at,
            ),
        )

    def list_harness_gate_attempts(self, manifest_id: str) -> list[dict[str, Any]]:
        """Every gate attempt recorded for a manifest, oldest first."""
        rows = self._all(
            "SELECT * FROM harness_gate_attempts WHERE manifest_id=? "
            "ORDER BY attempted_at, attempt_id",
            (manifest_id,),
        )
        return [
            {
                "attempt_id": row["attempt_id"],
                "manifest_id": row["manifest_id"],
                "content_hash": row["content_hash"],
                "status": row["status"],
                "verdict": row["verdict"],
                "failure_class": row["failure_class"],
                "report": json.loads(row["report_json"]) if row["report_json"] else None,
                "attempted_at": row["attempted_at"],
            }
            for row in rows
        ]

    def get_harness(self, manifest_id: str) -> HarnessRecord:
        row = self._one("SELECT * FROM harnesses WHERE manifest_id=?", (manifest_id,))
        if row is None:
            raise NotFound(f"harness not found: {manifest_id}")
        return self._harness_row(row)

    @staticmethod
    def _harness_row(row: sqlite3.Row) -> HarnessRecord:
        return HarnessRecord(
            manifest_id=row["manifest_id"],
            project_id=row["project_id"],
            source_id=row["source_id"],
            status=__import__("benchy.states", fromlist=["ManifestStatus"]).ManifestStatus(row["status"]),
            name=row["name"],
            version=row["version"],
            content_hash=row["content_hash"],
            manifest=json.loads(row["manifest_json"]),
            gate_report=json.loads(row["gate_report_json"]) if row["gate_report_json"] else None,
            confidence=row["confidence"],
            unresolved=json.loads(row["unresolved_json"] or "[]"),
            report_md=row["report_md"],
            engine=row["engine"],
            unsupported_reason=row["unsupported_reason"],
            created_at=row["created_at"],
            frozen_at=row["frozen_at"],
        )

    def list_harnesses(self, project_id: str) -> list[HarnessRecord]:
        return [
            self._harness_row(r)
            for r in self._all(
                "SELECT * FROM harnesses WHERE project_id=? ORDER BY created_at DESC", (project_id,)
            )
        ]

    def delete_harness(self, manifest_id: str) -> None:
        with self._tx() as c:
            # The attempt log is append-only within a harness's life, not after
            # it: `retry_gates` renames a manifest id and deletes the old row,
            # and rows left here would belong to no harness at all.
            c.execute("DELETE FROM harness_gate_attempts WHERE manifest_id=?", (manifest_id,))
            c.execute("DELETE FROM harnesses WHERE manifest_id=?", (manifest_id,))

    # -- benchmarks -------------------------------------------------------

    def save_benchmark(self, benchmark: Benchmark) -> Benchmark:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO benchmarks(benchmark_id,project_id,name,version,source,license,"
                "description,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    benchmark.benchmark_id,
                    benchmark.project_id,
                    benchmark.name,
                    benchmark.version,
                    benchmark.source,
                    benchmark.license,
                    benchmark.description,
                    benchmark.created_at,
                ),
            )
        return benchmark

    def get_benchmark(self, benchmark_id: str) -> Benchmark:
        row = self._one("SELECT * FROM benchmarks WHERE benchmark_id=?", (benchmark_id,))
        if row is None:
            raise NotFound(f"benchmark not found: {benchmark_id}")
        return Benchmark(
            benchmark_id=row["benchmark_id"],
            project_id=row["project_id"],
            name=row["name"],
            version=row["version"],
            source=row["source"],
            license=row["license"],
            description=row["description"],
            created_at=row["created_at"],
        )

    def list_benchmarks(self, project_id: str | None = None) -> list[Benchmark]:
        sql = "SELECT * FROM benchmarks"
        params: tuple[Any, ...] = ()
        if project_id:
            sql += " WHERE project_id=?"
            params = (project_id,)
        sql += " ORDER BY name"
        return [
            Benchmark(
                benchmark_id=r["benchmark_id"],
                project_id=r["project_id"],
                name=r["name"],
                version=r["version"],
                source=r["source"],
                license=r["license"],
                description=r["description"],
                created_at=r["created_at"],
            )
            for r in self._all(sql, params)
        ]

    def save_benchmark_version(
        self, version: BenchmarkVersion, secrets: dict[str, dict[str, Any]] | None = None
    ) -> BenchmarkVersion:
        secrets = secrets or {}
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO benchmark_versions(benchmark_version_id,benchmark_id,version,"
                "digest,verifier_mode,requirements_json,provenance_json,health,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    version.benchmark_version_id,
                    version.benchmark_id,
                    version.version,
                    version.digest,
                    version.verifier_mode,
                    canonical_json(version.requirements),
                    canonical_json(version.provenance),
                    version.health,
                    version.created_at,
                ),
            )
            for task in version.tasks:
                c.execute(
                    "INSERT OR REPLACE INTO tasks(benchmark_version_id,task_id,instruction,payload_json,"
                    "fingerprint) VALUES(?,?,?,?,?)",
                    (
                        version.benchmark_version_id,
                        task.task_id,
                        task.instruction,
                        canonical_json(task.to_dict()),
                        task.fingerprint,
                    ),
                )
                if task.task_id in secrets:
                    c.execute(
                        "INSERT OR REPLACE INTO task_secrets(benchmark_version_id,task_id,secrets_json) "
                        "VALUES(?,?,?)",
                        (
                            version.benchmark_version_id,
                            task.task_id,
                            canonical_json(secrets[task.task_id]),
                        ),
                    )
        return version

    def get_benchmark_version(
        self, benchmark_version_id: str, *, include_tasks: bool = True
    ) -> BenchmarkVersion:
        row = self._one(
            "SELECT * FROM benchmark_versions WHERE benchmark_version_id=?",
            (benchmark_version_id,),
        )
        if row is None:
            raise NotFound(f"benchmark version not found: {benchmark_version_id}")
        tasks: list[TaskDef] = []
        if include_tasks:
            tasks = [
                TaskDef.from_dict(json.loads(r["payload_json"]))
                for r in self._all(
                    "SELECT * FROM tasks WHERE benchmark_version_id=? ORDER BY task_id",
                    (benchmark_version_id,),
                )
            ]
        return BenchmarkVersion(
            benchmark_version_id=row["benchmark_version_id"],
            benchmark_id=row["benchmark_id"],
            version=row["version"],
            digest=row["digest"],
            verifier_mode=row["verifier_mode"],
            tasks=tasks,
            requirements=json.loads(row["requirements_json"] or "{}"),
            provenance=json.loads(row["provenance_json"] or "{}"),
            health=row["health"],
            created_at=row["created_at"],
        )

    def list_benchmark_versions(self, benchmark_id: str) -> list[BenchmarkVersion]:
        return [
            self.get_benchmark_version(r["benchmark_version_id"])
            for r in self._all(
                "SELECT benchmark_version_id FROM benchmark_versions WHERE benchmark_id=? "
                "ORDER BY created_at DESC",
                (benchmark_id,),
            )
        ]

    def task_secrets(self, benchmark_version_id: str, task_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT secrets_json FROM task_secrets WHERE benchmark_version_id=? AND task_id=?",
            (benchmark_version_id, task_id),
        )
        return json.loads(row["secrets_json"]) if row else {}

    def set_benchmark_health(self, benchmark_version_id: str, health: str) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE benchmark_versions SET health=? WHERE benchmark_version_id=?",
                (health, benchmark_version_id),
            )

    def save_task_health(
        self,
        benchmark_version_id: str,
        task_id: str,
        status: str,
        detail: str,
        report: dict[str, Any],
    ) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO task_health(benchmark_version_id,task_id,status,detail,"
                "report_json,checked_at) VALUES(?,?,?,?,?,?)",
                (benchmark_version_id, task_id, status, detail, canonical_json(report), now()),
            )

    def task_health(self, benchmark_version_id: str) -> dict[str, dict[str, Any]]:
        rows = self._all(
            "SELECT * FROM task_health WHERE benchmark_version_id=? ORDER BY task_id",
            (benchmark_version_id,),
        )
        return {
            row["task_id"]: {
                "task_id": row["task_id"],
                "status": row["status"],
                "detail": row["detail"],
                "report": json.loads(row["report_json"] or "{}"),
                "checked_at": row["checked_at"],
            }
            for row in rows
        }

    # -- async benchmark jobs --------------------------------------------

    def save_benchmark_job(self, job: dict[str, Any]) -> dict[str, Any]:
        job_id = str(job["job_id"])
        updated = float(job.get("updated_at") or now())
        job["updated_at"] = updated
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO benchmark_jobs(job_id,project_id,kind,status,job_json,"
                "created_at,updated_at,finished_at) VALUES(?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    str(job.get("project_id") or ""),
                    str(job.get("kind") or ""),
                    str(job.get("status") or "queued"),
                    canonical_json(job),
                    float(job.get("created_at") or updated),
                    updated,
                    job.get("finished_at"),
                ),
            )
        return job

    def get_benchmark_job(self, job_id: str) -> dict[str, Any]:
        row = self._one("SELECT job_json FROM benchmark_jobs WHERE job_id=?", (job_id,))
        if row is None:
            raise NotFound(f"benchmark job not found: {job_id}")
        return json.loads(row["job_json"] or "{}")

    def list_benchmark_jobs(
        self,
        project_id: Optional[str] = None,
        *,
        status: Optional[str] = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        sql = "SELECT job_json FROM benchmark_jobs"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id=?")
            params.append(project_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, int(limit)))
        return [json.loads(row["job_json"] or "{}") for row in self._all(sql, params)]

    def fail_interrupted_benchmark_jobs(
        self, reason: str = "interrupted by process restart"
    ) -> int:
        """Mark queued/running jobs failed after a crash.

        A job's thread cannot survive the process. Leaving the persisted row as
        ``running`` would make the UI poll forever, so recovery discloses the
        interruption instead of inventing a result.
        """
        rows = self._all(
            "SELECT job_json FROM benchmark_jobs WHERE status IN ('queued','running')"
        )
        count = 0
        for row in rows:
            job = json.loads(row["job_json"] or "{}")
            if job.get("status") not in {"queued", "running"}:
                continue
            job.update(
                {
                    "status": "failed",
                    "phase": "failed",
                    "message": reason,
                    "error": {
                        "type": "JobInterrupted",
                        "message": reason,
                        "phase": job.get("phase"),
                        "task_id": job.get("active_task_id"),
                    },
                    "finished_at": now(),
                    "updated_at": now(),
                }
            )
            self.save_benchmark_job(job)
            count += 1
        return count

    # -- endpoints / models ----------------------------------------------

    def save_endpoint(self, endpoint: ModelEndpoint) -> ModelEndpoint:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO endpoints(endpoint_id,project_id,provider,base_url,api_key_ref,"
                "label,models_json,pricing_json,rate_limits_json,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    endpoint.endpoint_id,
                    endpoint.project_id,
                    endpoint.provider,
                    endpoint.base_url,
                    endpoint.api_key_ref,
                    endpoint.label,
                    canonical_json([m.to_dict() for m in endpoint.models]),
                    canonical_json(endpoint.pricing),
                    canonical_json(endpoint.rate_limits),
                    endpoint.created_at,
                ),
            )
        return endpoint

    def get_endpoint(self, endpoint_id: str) -> ModelEndpoint:
        row = self._one("SELECT * FROM endpoints WHERE endpoint_id=?", (endpoint_id,))
        if row is None:
            raise NotFound(f"endpoint not found: {endpoint_id}")
        return self._endpoint_row(row)

    @staticmethod
    def _endpoint_row(row: sqlite3.Row) -> ModelEndpoint:
        from benchy.domain import ModelInfo

        return ModelEndpoint(
            endpoint_id=row["endpoint_id"],
            project_id=row["project_id"],
            provider=row["provider"],
            base_url=row["base_url"],
            api_key_ref=row["api_key_ref"],
            label=row["label"],
            models=[ModelInfo.from_dict(x) for x in json.loads(row["models_json"] or "[]")],
            pricing=json.loads(row["pricing_json"] or "{}"),
            rate_limits=json.loads(row["rate_limits_json"] or "{}"),
            created_at=row["created_at"],
        )

    def list_endpoints(self, project_id: str | None = None) -> list[ModelEndpoint]:
        sql = "SELECT * FROM endpoints"
        params: tuple[Any, ...] = ()
        if project_id:
            sql += " WHERE project_id=?"
            params = (project_id,)
        return [self._endpoint_row(r) for r in self._all(sql + " ORDER BY created_at", params)]

    def resolve_model(self, ref: str, project_id: str | None = None) -> ModelRef:
        """Resolve a model reference (mdl_ id, endpoint/model, or raw model id)."""
        endpoints = self.list_endpoints(project_id)
        for endpoint in endpoints:
            for model in endpoint.models:
                candidate = f"{endpoint.endpoint_id}::{model.model_id}"
                if ref in {
                    model.model_id,
                    endpoint.endpoint_id,
                    candidate,
                    f"{endpoint.endpoint_id}/{model.model_id}",
                }:
                    pricing = dict(endpoint.pricing)
                    pricing.update(model.pricing or {})
                    known, input_rate, output_rate, _status = resolve_pricing(pricing)
                    return ModelRef(
                        endpoint_id=endpoint.endpoint_id,
                        model_id=model.model_id,
                        label=model.label,
                        price_known=known,
                        input_per_1m=input_rate,
                        output_per_1m=output_rate,
                        pricing_source=str(pricing.get("source", "unknown")),
                        provider=endpoint.provider,
                        base_url=endpoint.base_url,
                        api_key_ref=endpoint.api_key_ref,
                    )
        raise NotFound(f"model not found: {ref}")

    # -- runs -------------------------------------------------------------

    def create_run(self, run: Run, trials: list[Trial]) -> Run:
        with self._tx() as c:
            existing = c.execute("SELECT run_id FROM runs WHERE run_id=?", (run.run_id,)).fetchone()
            if existing:
                raise Conflict(f"run id already exists: {run.run_id}")
            c.execute(
                "INSERT INTO runs(run_id,project_id,status,spec_json,spec_hash,plan_json,summary_json,"
                "recovery_json,labels_json,created_at,started_at,finished_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    run.run_id,
                    run.project_id,
                    run.status.value,
                    canonical_json(run.spec.to_dict()),
                    run.spec.spec_hash,
                    canonical_json(run.plan.to_dict()) if run.plan else None,
                    canonical_json(run.summary),
                    canonical_json(run.recovery),
                    canonical_json(run.labels),
                    run.created_at,
                    run.started_at,
                    run.finished_at,
                    now(),
                ),
            )
            for trial in trials:
                self._insert_trial(c, trial)
        return run

    @staticmethod
    def _insert_trial(c: sqlite3.Connection, trial: Trial) -> None:
        c.execute(
            "INSERT OR IGNORE INTO trials(trial_id,run_id,task_id,model_id,trial_index,"
            "benchmark_version_id,state,verdict,failure_class,excluded,exclude_reason,attempts,"
            "cost_usd,prompt_tokens,completion_tokens,duration_s,env_digest,manifest_hash,"
            "evidence_json,verification_json,lease_fence,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                trial.trial_id,
                trial.run_id,
                trial.task_id,
                trial.model_id,
                trial.trial_index,
                trial.benchmark_version_id,
                trial.state.value,
                trial.verdict.value if trial.verdict else None,
                trial.failure_class.value,
                1 if trial.excluded else 0,
                trial.exclude_reason,
                trial.attempts,
                trial.cost_usd,
                trial.prompt_tokens,
                trial.completion_tokens,
                trial.duration_s,
                trial.env_digest,
                trial.manifest_hash,
                canonical_json(trial.evidence),
                canonical_json(trial.verification),
                0,
                trial.created_at,
                trial.updated_at,
            ),
        )

    def get_run_row(self, run_id: str) -> sqlite3.Row:
        row = self._one("SELECT * FROM runs WHERE run_id=?", (run_id,))
        if row is None:
            raise NotFound(f"run not found: {run_id}")
        return row

    def get_run(self, run_id: str) -> Run:
        row = self.get_run_row(run_id)
        return Run(
            run_id=row["run_id"],
            project_id=row["project_id"],
            status=RunStatus(row["status"]),
            spec=RunSpec.from_dict(json.loads(row["spec_json"])),
            plan=RunPlan.from_dict(json.loads(row["plan_json"])) if row["plan_json"] else None,
            summary=json.loads(row["summary_json"] or "{}"),
            recovery=json.loads(row["recovery_json"] or "{}"),
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            labels=json.loads(row["labels_json"] or "{}"),
        )

    def list_runs(
        self,
        *,
        project_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[Run]:
        sql = "SELECT run_id FROM runs WHERE 1=1"
        params: list[Any] = []
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        if status:
            sql += " AND status=?"
            params.append(status)
        if cursor:
            sql += " AND created_at < ?"
            params.append(float(cursor))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        return [self.get_run(r["run_id"]) for r in self._all(sql, params)]

    def list_all_runs(self) -> list[Run]:
        """Every run, newest first. Retention needs an unbounded view."""
        return [
            self.get_run(r["run_id"])
            for r in self._all("SELECT run_id FROM runs ORDER BY created_at DESC")
        ]

    def active_run_ids(self) -> set[str]:
        """Run ids that must never be swept by retention.

        Non-terminal statuses are active by definition. A terminal row with an
        ``ACTIVE`` lease is also protected: the worker still owns a sandbox and
        the lease is the lock that proves it.
        """
        rows = self._all(
            "SELECT run_id FROM runs WHERE status NOT IN ('COMPLETED','FAILED','CANCELLED')"
        )
        ids = {r["run_id"] for r in rows}
        rows = self._all("SELECT DISTINCT run_id FROM leases WHERE status='ACTIVE'")
        ids.update(r["run_id"] for r in rows)
        return ids

    def delete_run(self, run_id: str) -> dict[str, int]:
        """Remove one run and every row that belongs to it.

        Artifact blobs are content-addressed and shared; they are not removed
        here. ``delete_artifacts`` is the separate, reference-counted sweep.
        """
        counts: dict[str, int] = {}
        with self._tx() as c:
            trials = c.execute(
                "SELECT trial_id FROM trials WHERE run_id=?", (run_id,)
            ).fetchall()
            attempts = 0
            for row in trials:
                attempts += c.execute(
                    "DELETE FROM attempts WHERE trial_id=?", (row["trial_id"],)
                ).rowcount
            counts["attempts"] = attempts
            for table in (
                "checkpoints",
                "actions",
                "events",
                "run_artifacts",
                "sandbox_groups",
                "leases",
                "trials",
                "assistant_incidents",
                "node_placements",
            ):
                counts[table] = c.execute(
                    f"DELETE FROM {table} WHERE run_id=?", (run_id,)
                ).rowcount
            # Guided-setup history is useful evidence about how a run was
            # created; detach it instead of deleting it.
            counts["setup_sessions_detached"] = c.execute(
                "UPDATE setup_sessions SET run_id='' WHERE run_id=?", (run_id,)
            ).rowcount
            counts["runs"] = c.execute(
                "DELETE FROM runs WHERE run_id=?", (run_id,)
            ).rowcount
        self._notify()
        return counts

    def add_trials(self, run_id: str, trials: list[Trial]) -> None:
        with self._tx() as c:
            for trial in trials:
                self._insert_trial(c, trial)
        self._notify()

    def revoke_active_leases(
        self,
        *,
        reason: str = "worker restarted",
        max_infra_retries: int = 2,
        holder_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Local-mode startup recovery: no other worker exists in this process.

        Active leases of a dead controller are reclaimed. ``holder_id`` scopes
        reclamation to one worker identity (the restarted local worker uses the
        same id); ``None`` reclaims every active lease and is reserved for
        single-worker local mode and tests. In a multi-worker deployment leases
        expire by TTL instead.

        The per-run ``retries.max_infra`` budget decides whether a trial is
        requeued or excluded, and the result says exactly which happened so the
        caller can write exclusion evidence (no silent exclusion).
        """
        recovered: list[dict[str, Any]] = []
        ts = now()
        with self._tx() as c:
            sql = "SELECT * FROM leases WHERE status='ACTIVE'"
            params: tuple[Any, ...] = ()
            if holder_id is not None:
                sql += " AND holder_id=?"
                params = (holder_id,)
            rows = c.execute(sql, params).fetchall()
            for row in rows:
                c.execute(
                    "UPDATE leases SET status='EXPIRED', heartbeat_at=? WHERE lease_id=?",
                    (ts, row["lease_id"]),
                )
                trial = c.execute(
                    "SELECT * FROM trials WHERE trial_id=?", (row["trial_id"],)
                ).fetchone()
                if trial is None or trial["state"] in {"VERDICT", "DEAD"}:
                    continue
                attempts = int(trial["attempts"] or 0)
                budget = self._max_infra_for_run(c, row["run_id"], max_infra_retries)
                retryable = attempts <= budget
                new_state = "PENDING" if retryable else "DEAD"
                exclude_reason = (
                    f"LEASE_LOST: {reason}; restarting from a clean environment"
                    if retryable
                    else f"LEASE_LOST: {reason}; retry budget exhausted "
                         f"({attempts} attempt(s) > max_infra={budget})"
                )
                c.execute(
                    "UPDATE trials SET state=?, failure_class='LEASE_LOST', excluded=?, "
                    "exclude_reason=?, verdict=NULL, lease_fence=0, updated_at=? WHERE trial_id=?",
                    (
                        new_state,
                        0 if retryable else 1,
                        exclude_reason,
                        ts,
                        row["trial_id"],
                    ),
                )
                c.execute(
                    "UPDATE attempts SET state='INTERRUPTED', failure_class='LEASE_LOST', "
                    "reason=?, finished_at=? WHERE trial_id=? AND attempt=?",
                    (reason, ts, row["trial_id"], row["attempt"]),
                )
                recovered.append(
                    {
                        "trial_id": row["trial_id"],
                        "run_id": row["run_id"],
                        "lease_id": row["lease_id"],
                        "holder_id": row["holder_id"],
                        "attempts": attempts,
                        "retryable": retryable,
                        "state": new_state,
                        "exclude_reason": exclude_reason,
                    }
                )
        if recovered:
            self._notify()
            for item in recovered:
                self.append_event(
                    item["run_id"],
                    "trial.interrupted",
                    {
                        "reason": f"LEASE_LOST: {reason}",
                        "failure_class": "LEASE_LOST",
                        "lease_id": item["lease_id"],
                        "retryable": item["retryable"],
                    },
                    trial_id=item["trial_id"],
                )
                self.append_event(
                    item["run_id"],
                    "lease.expired",
                    {"lease_id": item["lease_id"], "reason": reason},
                    trial_id=item["trial_id"],
                )
        return recovered

    @staticmethod
    def _max_infra_for_run(
        conn: sqlite3.Connection, run_id: str, fallback: int
    ) -> int:
        """Read the frozen per-run infra retry budget (fallback for old rows)."""
        row = conn.execute(
            "SELECT spec_json FROM runs WHERE run_id=?", (run_id,)
        ).fetchone()
        if row is None:
            return int(fallback)
        try:
            spec = json.loads(row["spec_json"] or "{}")
            value = (spec.get("retries") or {}).get("max_infra")
        except (ValueError, TypeError):
            return int(fallback)
        if value is None:
            return int(fallback)
        try:
            return max(0, int(value))
        except (ValueError, TypeError):
            return int(fallback)


    def set_run_status(self, run_id: str, status: RunStatus | str, *, reason: str = "") -> None:
        status = RunStatus(status)
        with self._tx() as c:
            row = c.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise NotFound(f"run not found: {run_id}")
            fields = ["status=?", "updated_at=?"]
            params: list[Any] = [status.value, now()]
            if status is RunStatus.RUNNING:
                fields.append("started_at=COALESCE(started_at, ?)")
                params.append(now())
            if status in {RunStatus.QUEUED, RunStatus.RUNNING}:
                fields.append("finished_at=NULL")
            if status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}:
                fields.append("finished_at=?")
                params.append(now())
            params.append(run_id)
            c.execute(f"UPDATE runs SET {', '.join(fields)} WHERE run_id=?", tuple(params))
        self._notify()

    def set_run_finalization(
        self,
        run_id: str,
        status: RunStatus | str,
        *,
        summary: dict[str, Any],
        md: str,
        html: str,
        recovery: dict[str, Any],
    ) -> None:
        """Seal a finished run in one write.

        Status, report, summary and recovery land in the same UPDATE, so a
        reader can never observe ``runs.status`` disagreeing with
        ``report_json->run->status``.  That disagreement is what a
        cross-process finalize race produced on the live store
        (``run_29f0d35676127326``): the loser recorded ``FAILED`` while the
        winner sealed a COMPLETED report.
        """
        status = RunStatus(status)
        stamp = now()
        with self._tx() as c:
            row = c.execute("SELECT status FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None:
                raise NotFound(f"run not found: {run_id}")
            c.execute(
                "UPDATE runs SET status=?, report_json=?, report_md=?, report_html=?, "
                "summary_json=?, recovery_json=?, finished_at=?, updated_at=? "
                "WHERE run_id=?",
                (
                    status.value,
                    canonical_json(summary),
                    md,
                    html,
                    canonical_json(summary),
                    canonical_json(recovery),
                    stamp,
                    stamp,
                    run_id,
                ),
            )
        self._notify()

    def set_run_plan(self, run_id: str, plan: RunPlan) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET plan_json=?, updated_at=? WHERE run_id=?",
                (canonical_json(plan.to_dict()), now(), run_id),
            )

    def set_run_summary(self, run_id: str, summary: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET summary_json=?, updated_at=? WHERE run_id=?",
                (canonical_json(summary), now(), run_id),
            )

    def set_run_recovery(self, run_id: str, recovery: dict[str, Any]) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET recovery_json=?, updated_at=? WHERE run_id=?",
                (canonical_json(recovery), now(), run_id),
            )

    def set_run_reports(self, run_id: str, *, json_report: dict, md: str, html: str) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET report_json=?, report_md=?, report_html=?, updated_at=? WHERE run_id=?",
                (canonical_json(json_report), md, html, now(), run_id),
            )

    def get_report(self, run_id: str) -> dict[str, Any]:
        row = self.get_run_row(run_id)
        return {
            "json": json.loads(row["report_json"]) if row["report_json"] else None,
            "md": row["report_md"],
            "html": row["report_html"],
        }

    # -- trials -----------------------------------------------------------

    def _trial_row(self, row: sqlite3.Row) -> Trial:
        return Trial(
            trial_id=row["trial_id"],
            run_id=row["run_id"],
            task_id=row["task_id"],
            model_id=row["model_id"],
            trial_index=row["trial_index"],
            benchmark_version_id=row["benchmark_version_id"],
            state=TrialState(row["state"]),
            verdict=(__import__("benchy.states", fromlist=["Verdict"]).Verdict(row["verdict"]) if row["verdict"] else None),
            failure_class=__import__("benchy.states", fromlist=["FailureClass"]).FailureClass(
                row["failure_class"]
            ),
            excluded=bool(row["excluded"]),
            exclude_reason=row["exclude_reason"],
            attempts=row["attempts"],
            cost_usd=row["cost_usd"],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            duration_s=row["duration_s"],
            env_digest=row["env_digest"],
            manifest_hash=row["manifest_hash"],
            evidence=json.loads(row["evidence_json"] or "{}"),
            verification=json.loads(row["verification_json"] or "{}"),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def get_trial(self, trial_id: str) -> Trial:
        row = self._one("SELECT * FROM trials WHERE trial_id=?", (trial_id,))
        if row is None:
            raise NotFound(f"trial not found: {trial_id}")
        return self._trial_row(row)

    def list_trials(
        self,
        run_id: str,
        *,
        state: str | None = None,
        model_id: str | None = None,
        task_id: str | None = None,
        limit: int = 1000,
        offset: int = 0,
    ) -> list[Trial]:
        sql = "SELECT * FROM trials WHERE run_id=?"
        params: list[Any] = [run_id]
        if state:
            sql += " AND state=?"
            params.append(state)
        if model_id:
            sql += " AND model_id=?"
            params.append(model_id)
        if task_id:
            sql += " AND task_id=?"
            params.append(task_id)
        sql += " ORDER BY task_id, model_id, trial_index LIMIT ? OFFSET ?"
        params.extend([int(limit), int(offset)])
        return [self._trial_row(r) for r in self._all(sql, params)]

    def save_trial(self, trial: Trial, *, fence: int | None = None) -> bool:
        """Persist a trial. With ``fence``, a stale worker write is rejected."""
        with self._tx() as c:
            where = "trial_id=?"
            params_tail: list[Any] = [trial.trial_id]
            if fence is not None:
                where += " AND lease_fence=?"
                params_tail.append(int(fence))
            cur = c.execute(
                "UPDATE trials SET state=?, verdict=?, failure_class=?, excluded=?, exclude_reason=?,"
                "attempts=?, cost_usd=?, prompt_tokens=?, completion_tokens=?, duration_s=?,"
                "env_digest=?, manifest_hash=?, evidence_json=?, verification_json=?, updated_at=? "
                f"WHERE {where}",
                (
                    trial.state.value,
                    trial.verdict.value if trial.verdict else None,
                    trial.failure_class.value,
                    1 if trial.excluded else 0,
                    trial.exclude_reason,
                    trial.attempts,
                    trial.cost_usd,
                    trial.prompt_tokens,
                    trial.completion_tokens,
                    trial.duration_s,
                    trial.env_digest,
                    trial.manifest_hash,
                    canonical_json(trial.evidence),
                    canonical_json(trial.verification),
                    now(),
                    *params_tail,
                ),
            )
            ok = cur.rowcount > 0
        if ok:
            self._notify()
        return ok

    def set_trial_state(
        self,
        trial_id: str,
        state: TrialState,
        *,
        fence: int | None = None,
        **fields: Any,
    ) -> bool:
        allowed = {
            "verdict",
            "failure_class",
            "excluded",
            "exclude_reason",
            "attempts",
            "cost_usd",
            "prompt_tokens",
            "completion_tokens",
            "duration_s",
            "env_digest",
            "manifest_hash",
            "evidence",
            "verification",
            "lease_fence",
        }
        sets = ["state=?", "updated_at=?"]
        params: list[Any] = [state.value, now()]
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"unknown trial field: {key}")
            if key in {"evidence", "verification"}:
                sets.append(f"{key}_json=?")
                params.append(canonical_json(value))
            elif key in {"excluded"}:
                sets.append("excluded=?")
                params.append(1 if value else 0)
            elif key == "verdict":
                sets.append("verdict=?")
                params.append(value.value if value else None)
            elif key == "failure_class":
                sets.append("failure_class=?")
                params.append(value.value if value else "NONE")
            else:
                sets.append(f"{key}=?")
                params.append(value)
        where = "trial_id=?"
        params.append(trial_id)
        if fence is not None:
            where += " AND lease_fence=?"
            params.append(int(fence))
        with self._tx() as c:
            cur = c.execute(f"UPDATE trials SET {', '.join(sets)} WHERE {where}", tuple(params))
            ok = cur.rowcount > 0
        if ok:
            self._notify()
        return ok

    def requeue_trial(self, trial_id: str, *, reason: str) -> bool:
        trial = self.get_trial(trial_id)
        if trial.state in {TrialState.PENDING, TrialState.PROVISIONING, TrialState.READY,
                           TrialState.RUNNING, TrialState.COLLECTING, TrialState.VERIFYING}:
            raise Conflict(f"trial {trial_id} is already active ({trial.state.value})")
        with self._tx() as c:
            c.execute(
                "UPDATE trials SET state='PENDING', verdict=NULL, failure_class='NONE', excluded=0,"
                "exclude_reason='', lease_fence=0, updated_at=? WHERE trial_id=?",
                (now(), trial_id),
            )
            c.execute(
                "UPDATE leases SET status='RELEASED' WHERE trial_id=? AND status='ACTIVE'",
                (trial_id,),
            )
        self._notify()
        return True

    def run_trial_counts(self, run_id: str) -> dict[str, int]:
        rows = self._all(
            "SELECT state, COUNT(*) AS n FROM trials WHERE run_id=? GROUP BY state", (run_id,)
        )
        return {r["state"]: int(r["n"]) for r in rows}

    def run_terminal(self, run_id: str) -> bool:
        row = self._one(
            "SELECT COUNT(*) AS n FROM trials WHERE run_id=? AND state NOT IN ('VERDICT','DEAD')",
            (run_id,),
        )
        return int(row["n"] or 0) == 0

    # -- worker registry --------------------------------------------------
    #
    # One home is executed by one worker process. The row is a heartbeat, not
    # a lock: a crashed worker's row is pruned when its pid is gone on this
    # host or when its heartbeat is older than the TTL, so a restart is never
    # blocked by a corpse.

    @staticmethod
    def _worker_row(row: Any) -> dict[str, Any]:
        try:
            build = json.loads(row["build_json"] or "{}")
        except (TypeError, ValueError):
            build = {}
        return {
            "worker_key": row["worker_key"],
            "host": row["host"],
            "pid": int(row["pid"]),
            "holder_id": row["holder_id"],
            "build": build if isinstance(build, dict) else {},
            "started_at": float(row["started_at"]),
            "heartbeat_at": float(row["heartbeat_at"]),
        }

    def _prune_workers(self, c: sqlite3.Connection, *, cutoff: float, host: str) -> None:
        c.execute("DELETE FROM workers WHERE heartbeat_at < ?", (cutoff,))
        for row in c.execute("SELECT worker_key, host, pid FROM workers").fetchall():
            if row["host"] == host and not _pid_alive(int(row["pid"])):
                c.execute("DELETE FROM workers WHERE worker_key=?", (row["worker_key"],))

    def live_workers(self, *, ttl_s: float, host: str = "") -> list[dict[str, Any]]:
        """Workers whose heartbeat is fresh, stale rows pruned in the same pass."""
        cutoff = now() - max(1.0, float(ttl_s))
        with self._tx() as c:
            self._prune_workers(c, cutoff=cutoff, host=host)
            rows = c.execute(
                "SELECT * FROM workers WHERE heartbeat_at >= ? ORDER BY started_at",
                (cutoff,),
            ).fetchall()
        return [self._worker_row(row) for row in rows]

    def register_worker(
        self,
        *,
        worker_key: str,
        host: str,
        pid: int,
        holder_id: str,
        build: dict[str, Any],
        ttl_s: float,
    ) -> list[dict[str, Any]]:
        """Claim the home for this process, or return the workers already there.

        An empty list means registered. A non-empty list is the refusal: another
        live process is executing this database, and two workers on one queue is
        how a live lease gets revoked as "worker restarted" (LEASE_LOST).
        """
        ts = now()
        cutoff = ts - max(1.0, float(ttl_s))
        with self._tx() as c:
            self._prune_workers(c, cutoff=cutoff, host=host)
            others = [
                self._worker_row(row)
                for row in c.execute(
                    "SELECT * FROM workers WHERE worker_key<>? ORDER BY started_at",
                    (worker_key,),
                ).fetchall()
            ]
            if others:
                return others
            c.execute(
                "INSERT INTO workers(worker_key,host,pid,holder_id,build_json,started_at,heartbeat_at) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(worker_key) DO UPDATE SET "
                "heartbeat_at=excluded.heartbeat_at, build_json=excluded.build_json, "
                "pid=excluded.pid, host=excluded.host",
                (worker_key, host, pid, holder_id, canonical_json(build), ts, ts),
            )
        return []

    def heartbeat_worker(self, worker_key: str) -> bool:
        with self._tx() as c:
            row = c.execute(
                "UPDATE workers SET heartbeat_at=? WHERE worker_key=?", (now(), worker_key)
            )
            return row.rowcount > 0

    def unregister_worker(self, worker_key: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM workers WHERE worker_key=?", (worker_key,))

    # -- queue / leases ---------------------------------------------------

    def claim_next_trial(
        self,
        *,
        holder_id: str,
        node_id: str,
        ttl_s: int = 60,
    ) -> Optional[Claim]:
        with self._tx() as c:
            row = c.execute(
                "SELECT t.* FROM trials t JOIN runs r ON r.run_id=t.run_id "
                "WHERE t.state='PENDING' AND t.excluded=0 AND r.status IN ('QUEUED','RUNNING') "
                "AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.trial_id=t.trial_id AND l.status='ACTIVE') "
                "AND (SELECT COUNT(*) FROM leases l2 WHERE l2.run_id=t.run_id AND l2.status='ACTIVE') "
                "    < CAST(COALESCE(json_extract(r.spec_json, '$.concurrency.max_trials'), 2) AS INTEGER) "
                "ORDER BY t.created_at, t.trial_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            trial_id = row["trial_id"]
            run_id = row["run_id"]
            fence_row = c.execute(
                "SELECT COALESCE(MAX(fence),0) AS f FROM leases WHERE trial_id=?", (trial_id,)
            ).fetchone()
            fence = int(fence_row["f"] or 0) + 1
            attempt_no = int(row["attempts"] or 0) + 1
            ts = now()
            group_id = f"grp_{__import__('uuid').uuid4().hex[:12]}"
            lease = Lease(
                lease_id=f"lease_{__import__('uuid').uuid4().hex[:12]}",
                trial_id=trial_id,
                run_id=run_id,
                node_id=node_id,
                group_id=group_id,
                holder_id=holder_id,
                fence=fence,
                attempt=attempt_no,
                acquired_at=ts,
                heartbeat_at=ts,
                expires_at=ts + ttl_s,
            )
            c.execute(
                "INSERT INTO leases(lease_id,trial_id,run_id,node_id,group_id,holder_id,fence,attempt,"
                "acquired_at,heartbeat_at,expires_at,status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    lease.lease_id,
                    lease.trial_id,
                    lease.run_id,
                    lease.node_id,
                    lease.group_id,
                    lease.holder_id,
                    lease.fence,
                    lease.attempt,
                    lease.acquired_at,
                    lease.heartbeat_at,
                    lease.expires_at,
                    lease.status.value,
                ),
            )
            c.execute(
                "UPDATE trials SET state='PROVISIONING', attempts=?, lease_fence=?, updated_at=? "
                "WHERE trial_id=? AND state='PENDING'",
                (attempt_no, fence, ts, trial_id),
            )
            c.execute(
                "INSERT INTO attempts(attempt_id,trial_id,attempt,state,failure_class,reason,started_at,"
                "idempotency_key) VALUES(?,?,?,?,?,?,?,?)",
                (
                    f"att_{__import__('uuid').uuid4().hex[:12]}",
                    trial_id,
                    attempt_no,
                    "RUNNING",
                    "NONE",
                    "",
                    ts,
                    f"{trial_id}:{attempt_no}",
                ),
            )
            c.execute(
                "UPDATE runs SET status=CASE WHEN status='QUEUED' THEN 'RUNNING' ELSE status END, "
                "started_at=COALESCE(started_at, ?), updated_at=? WHERE run_id=?",
                (ts, ts, run_id),
            )
        self._notify()
        attempt_row = self._one(
            "SELECT * FROM attempts WHERE trial_id=? AND attempt=?", (trial_id, attempt_no)
        )
        attempt = Attempt.from_dict(
            {
                "attempt_id": attempt_row["attempt_id"],
                "trial_id": attempt_row["trial_id"],
                "attempt": attempt_row["attempt"],
                "state": attempt_row["state"],
                "failure_class": attempt_row["failure_class"],
                "reason": attempt_row["reason"],
                "started_at": attempt_row["started_at"],
                "finished_at": attempt_row["finished_at"],
                "idempotency_key": attempt_row["idempotency_key"],
            }
        )
        return Claim(trial=self.get_trial(trial_id), lease=lease, attempt=attempt)

    def heartbeat(self, lease_id: str, fence: int, *, ttl_s: int = 60) -> bool:
        ts = now()
        with self._tx() as c:
            cur = c.execute(
                "UPDATE leases SET heartbeat_at=?, expires_at=? "
                "WHERE lease_id=? AND fence=? AND status='ACTIVE'",
                (ts, ts + ttl_s, lease_id, fence),
            )
            return cur.rowcount > 0

    def release_lease(self, lease_id: str, *, fence: int | None = None) -> bool:
        with self._tx() as c:
            sql = "UPDATE leases SET status='RELEASED' WHERE lease_id=? AND status='ACTIVE'"
            params: list[Any] = [lease_id]
            if fence is not None:
                sql += " AND fence=?"
                params.append(fence)
            return c.execute(sql, tuple(params)).rowcount > 0

    def active_lease(self, trial_id: str) -> Optional[Lease]:
        row = self._one(
            "SELECT * FROM leases WHERE trial_id=? AND status='ACTIVE' ORDER BY fence DESC LIMIT 1",
            (trial_id,),
        )
        if row is None:
            return None
        return Lease(
            lease_id=row["lease_id"],
            trial_id=row["trial_id"],
            run_id=row["run_id"],
            node_id=row["node_id"],
            group_id=row["group_id"],
            holder_id=row["holder_id"],
            fence=row["fence"],
            attempt=row["attempt"],
            acquired_at=row["acquired_at"],
            heartbeat_at=row["heartbeat_at"],
            expires_at=row["expires_at"],
            status=LeaseStatus(row["status"]),
        )

    def expire_leases(self, *, max_infra_retries: int = 2) -> list[dict[str, Any]]:
        expired: list[dict[str, Any]] = []
        ts = now()
        with self._tx() as c:
            rows = c.execute(
                "SELECT * FROM leases WHERE status='ACTIVE' AND expires_at < ?", (ts,)
            ).fetchall()
            for row in rows:
                c.execute("UPDATE leases SET status='EXPIRED' WHERE lease_id=?", (row["lease_id"],))
                trial = c.execute(
                    "SELECT * FROM trials WHERE trial_id=?", (row["trial_id"],)
                ).fetchone()
                if trial is None or trial["state"] in {"VERDICT", "DEAD"}:
                    continue
                attempts = int(trial["attempts"] or 0)
                budget = self._max_infra_for_run(c, row["run_id"], max_infra_retries)
                retryable = attempts <= budget
                new_state = "PENDING" if retryable else "DEAD"
                exclude_reason = (
                    f"LEASE_LOST: worker heartbeat expired after {attempts} attempt(s)"
                    if retryable
                    else f"LEASE_LOST: worker heartbeat expired; retry budget exhausted "
                         f"({attempts} attempt(s) > max_infra={budget})"
                )
                c.execute(
                    "UPDATE trials SET state=?, failure_class='LEASE_LOST', excluded=?, exclude_reason=?, "
                    "verdict=NULL, lease_fence=0, updated_at=? WHERE trial_id=?",
                    (
                        new_state,
                        0 if retryable else 1,
                        exclude_reason,
                        ts,
                        row["trial_id"],
                    ),
                )
                try:
                    c.execute(
                        "UPDATE attempts SET state='INTERRUPTED', failure_class='LEASE_LOST', "
                        "reason=?, finished_at=? WHERE trial_id=? AND attempt=?",
                        ("lease expired", ts, row["trial_id"], row["attempt"]),
                    )
                except sqlite3.Error:
                    pass
                expired.append(
                    {
                        "trial_id": row["trial_id"],
                        "run_id": row["run_id"],
                        "lease_id": row["lease_id"],
                        "attempts": attempts,
                        "retryable": retryable,
                        "state": new_state,
                        "exclude_reason": exclude_reason,
                    }
                )
        if expired:
            self._notify()
            for item in expired:
                self.append_event(
                    item["run_id"],
                    "trial.interrupted",
                    {
                        "reason": "LEASE_LOST: worker heartbeat expired",
                        "failure_class": "LEASE_LOST",
                        "retryable": item["retryable"],
                    },
                    trial_id=item["trial_id"],
                )
        return expired

    def active_lease_count(self, run_id: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM leases WHERE run_id=? AND status='ACTIVE'", (run_id,)
        )
        return int(row["n"] or 0)

    # -- preempt requests (cross-process checkpoint handshake) -------------

    def create_preempt_request(
        self,
        *,
        node_id: str,
        trial_id: str,
        run_id: str,
        reason: str = "",
        requested_by: str = "cli",
        timeout_s: float = 10.0,
    ) -> dict[str, Any]:
        """Ask the worker that owns ``trial_id``'s lease to checkpoint it.

        The request is durable so a CLI process can wait on it while a separate
        worker process performs the capture. Expired requests are never acted
        on; the caller gets ``EXPIRED`` back and must requeue without a
        checkpoint, with the reason disclosed.
        """
        ts = now()
        request_id = f"pcr_{uuid.uuid4().hex[:12]}"
        with self._tx() as c:
            c.execute(
                "INSERT INTO preempt_requests(request_id,node_id,trial_id,run_id,reason,state,"
                "requested_by,checkpoint_id,detail,created_at,updated_at,expires_at) "
                "VALUES(?,?,?,?,?,'PENDING',?,'','',?,?,?)",
                (
                    request_id,
                    node_id,
                    trial_id,
                    run_id,
                    reason,
                    requested_by,
                    ts,
                    ts,
                    ts + max(0.1, float(timeout_s)),
                ),
            )
        self._notify()
        return self.get_preempt_request(request_id) or {}

    def get_preempt_request(self, request_id: str) -> Optional[dict[str, Any]]:
        row = self._one(
            "SELECT * FROM preempt_requests WHERE request_id=?", (request_id,)
        )
        return self._preempt_row(row) if row is not None else None

    def list_preempt_requests(
        self,
        *,
        node_id: str | None = None,
        state: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM preempt_requests WHERE 1=1"
        params: list[Any] = []
        if node_id is not None:
            sql += " AND node_id=?"
            params.append(node_id)
        if state is not None:
            sql += " AND state=?"
            params.append(state)
        sql += " ORDER BY created_at, request_id LIMIT ?"
        params.append(int(limit))
        return [self._preempt_row(row) for row in self._all(sql, params)]

    @staticmethod
    def _preempt_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "request_id": row["request_id"],
            "node_id": row["node_id"],
            "trial_id": row["trial_id"],
            "run_id": row["run_id"],
            "reason": row["reason"],
            "state": row["state"],
            "requested_by": row["requested_by"],
            "checkpoint_id": row["checkpoint_id"],
            "detail": row["detail"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "expires_at": row["expires_at"],
        }

    def claim_preempt_request(self, request_id: str) -> bool:
        """Atomically take a PENDING request so only one worker captures it."""
        ts = now()
        with self._tx() as c:
            cur = c.execute(
                "UPDATE preempt_requests SET state='RUNNING', updated_at=? "
                "WHERE request_id=? AND state='PENDING' AND expires_at >= ?",
                (ts, request_id, ts),
            )
            ok = cur.rowcount > 0
        if ok:
            self._notify()
        return ok

    def finish_preempt_request(
        self,
        request_id: str,
        *,
        state: str,
        checkpoint_id: str = "",
        detail: str = "",
    ) -> bool:
        if state not in {"DONE", "FAILED", "UNAVAILABLE", "EXPIRED"}:
            raise ValueError(f"unknown preempt request state: {state}")
        with self._tx() as c:
            cur = c.execute(
                "UPDATE preempt_requests SET state=?, checkpoint_id=?, detail=?, updated_at=? "
                "WHERE request_id=? AND state IN ('PENDING','RUNNING')",
                (state, checkpoint_id, detail[:1000], now(), request_id),
            )
            ok = cur.rowcount > 0
        if ok:
            self._notify()
        return ok

    def expire_preempt_requests(self) -> list[str]:
        """Mark requests nobody serviced before their deadline as EXPIRED."""
        ts = now()
        with self._tx() as c:
            rows = c.execute(
                "SELECT request_id FROM preempt_requests "
                "WHERE state IN ('PENDING','RUNNING') AND expires_at < ?",
                (ts,),
            ).fetchall()
            for row in rows:
                c.execute(
                    "UPDATE preempt_requests SET state='EXPIRED', detail=?, updated_at=? "
                    "WHERE request_id=? AND state IN ('PENDING','RUNNING')",
                    ("deadline passed before a worker serviced the request", ts, row["request_id"]),
                )
        if rows:
            self._notify()
        return [row["request_id"] for row in rows]

    def wait_preempt_request(
        self, request_id: str, *, timeout_s: float = 10.0, poll_s: float = 0.05
    ) -> Optional[dict[str, Any]]:
        """Block until the request reaches a terminal state or the deadline.

        A timed-out request is marked ``EXPIRED`` by the caller (or the next
        sweep), never silently treated as success.
        """
        deadline = time.time() + max(0.0, float(timeout_s))
        request = self.get_preempt_request(request_id)
        while request is not None and request["state"] in {"PENDING", "RUNNING"}:
            if time.time() >= deadline:
                break
            time.sleep(min(max(0.01, poll_s), 0.25))
            request = self.get_preempt_request(request_id)
        return request

    # -- attempts ---------------------------------------------------------

    def finish_attempt(
        self,
        trial_id: str,
        attempt: int,
        *,
        state: str,
        failure_class: str = "NONE",
        reason: str = "",
    ) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE attempts SET state=?, failure_class=?, reason=?, finished_at=? "
                "WHERE trial_id=? AND attempt=?",
                (state, failure_class, reason[:1000], now(), trial_id, attempt),
            )

    def list_attempts(self, trial_id: str) -> list[Attempt]:
        rows = self._all(
            "SELECT * FROM attempts WHERE trial_id=? ORDER BY attempt", (trial_id,)
        )
        return [
            Attempt.from_dict(
                {
                    "attempt_id": r["attempt_id"],
                    "trial_id": r["trial_id"],
                    "attempt": r["attempt"],
                    "state": r["state"],
                    "failure_class": r["failure_class"],
                    "reason": r["reason"],
                    "started_at": r["started_at"],
                    "finished_at": r["finished_at"],
                    "idempotency_key": r["idempotency_key"],
                }
            )
            for r in rows
        ]

    # -- events -----------------------------------------------------------

    def append_event(
        self,
        run_id: str,
        kind: str,
        data: Optional[dict[str, Any]] = None,
        *,
        trial_id: Optional[str] = None,
        node_id: Optional[str] = None,
        actor: Optional[dict[str, str]] = None,
        mirror: bool = True,
    ) -> Event:
        actor = actor or {"type": "system", "id": "benchy"}
        with self._tx() as c:
            row = c.execute(
                "SELECT COALESCE(MAX(seq),0) AS s FROM events WHERE run_id=?", (run_id,)
            ).fetchone()
            seq = int(row["s"] or 0) + 1
            event = Event(
                seq=seq,
                run_id=run_id,
                kind=kind,
                data=dict(data or {}),
                trial_id=trial_id,
                node_id=node_id,
                actor=actor,
            )
            c.execute(
                "INSERT INTO events(run_id,seq,event_id,ts,kind,trial_id,node_id,actor_json,data_json) "
                "VALUES(?,?,?,?,?,?,?,?,?)",
                (
                    run_id,
                    seq,
                    event.event_id,
                    event.ts,
                    kind,
                    trial_id,
                    node_id,
                    canonical_json(event.actor),
                    canonical_json(event.data),
                ),
            )
        if mirror:
            self._append_jsonl(event)
        self._notify()
        return event

    def _append_jsonl(self, event: Event) -> None:
        try:
            path = self.settings.run_events_path(event.run_id)
            with open(path, "a", encoding="utf-8") as f:
                f.write(canonical_json(event.to_dict()) + "\n")
                f.flush()
                import os

                os.fsync(f.fileno())
        except OSError:
            # The DB remains the source of truth; a bundle export regenerates
            # the JSONL from the DB. Never let a mirror failure kill a worker.
            pass

    def list_events(
        self,
        run_id: str,
        *,
        after_seq: int = 0,
        limit: int = 500,
        kind: str | None = None,
        trial_id: str | None = None,
        tail: bool = False,
    ) -> list[Event]:
        sql = "SELECT * FROM events WHERE run_id=? AND seq>?"
        params: list[Any] = [run_id, int(after_seq)]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        if trial_id:
            sql += " AND trial_id=?"
            params.append(trial_id)
        # `limit` windows forward from the cursor by default, so a caller that
        # asks for "the latest event" gets the oldest ones instead. `tail=True`
        # selects the newest `limit` rows; they are still returned oldest-first
        # so timelines keep their ordering.
        sql += " ORDER BY seq DESC LIMIT ?" if tail else " ORDER BY seq LIMIT ?"
        params.append(int(limit))
        rows = self._all(sql, params)
        if tail:
            rows = list(reversed(rows))
        return [
            Event(
                seq=r["seq"],
                run_id=r["run_id"],
                kind=r["kind"],
                data=json.loads(r["data_json"] or "{}"),
                event_id=r["event_id"],
                ts=r["ts"],
                trial_id=r["trial_id"],
                node_id=r["node_id"],
                actor=json.loads(r["actor_json"] or "{}"),
            )
            for r in rows
        ]

    def event_seq(self, run_id: str) -> int:
        row = self._one("SELECT COALESCE(MAX(seq),0) AS s FROM events WHERE run_id=?", (run_id,))
        return int(row["s"] or 0)

    def wait_for_events(self, run_id: str, after_seq: int, timeout: float = 1.0) -> list[Event]:
        deadline = time.time() + timeout
        while True:
            events = self.list_events(run_id, after_seq=after_seq, limit=1000)
            if events:
                return events
            remaining = deadline - time.time()
            if remaining <= 0:
                return []
            with self._change:
                self._change.wait(min(remaining, 0.5))

    def _notify(self) -> None:
        with self._change:
            self._change.notify_all()

    # -- actions ----------------------------------------------------------

    def save_action(self, action: Action) -> Action:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO actions(action_id,run_id,trial_id,task_id,type,actor_json,"
                "reason,payload_json,status,result_json,evidence_refs_json,episode_id,idempotency_key,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    action.action_id,
                    action.run_id,
                    action.trial_id,
                    action.task_id,
                    action.type.value,
                    canonical_json(action.actor),
                    action.reason,
                    canonical_json(action.payload),
                    action.status.value,
                    canonical_json(action.result) if action.result is not None else None,
                    canonical_json(action.evidence_refs),
                    action.episode_id,
                    action.idempotency_key,
                    action.created_at,
                    action.updated_at,
                ),
            )
        return action

    def update_action(
        self, action_id: str, *, status: str, result: Optional[dict[str, Any]] = None
    ) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE actions SET status=?, result_json=?, updated_at=? WHERE action_id=?",
                (status, canonical_json(result) if result is not None else None, now(), action_id),
            )

    def get_action(self, action_id: str) -> Action:
        row = self._one("SELECT * FROM actions WHERE action_id=?", (action_id,))
        if row is None:
            raise NotFound(f"action not found: {action_id}")
        return self._action_row(row)

    @staticmethod
    def _action_row(row: sqlite3.Row) -> Action:
        return Action.from_dict(
            {
                "action_id": row["action_id"],
                "run_id": row["run_id"],
                "trial_id": row["trial_id"],
                "task_id": row["task_id"],
                "type": row["type"],
                "actor": json.loads(row["actor_json"] or "{}"),
                "reason": row["reason"],
                "payload": json.loads(row["payload_json"] or "{}"),
                "status": row["status"],
                "result": json.loads(row["result_json"]) if row["result_json"] else None,
                "evidence_refs": json.loads(row["evidence_refs_json"] or "[]"),
                "episode_id": row["episode_id"],
                "idempotency_key": row["idempotency_key"],
                "created_at": row["created_at"],
                "updated_at": row["updated_at"],
            }
        )

    def list_actions(self, run_id: str) -> list[Action]:
        return [
            self._action_row(r)
            for r in self._all(
                "SELECT * FROM actions WHERE run_id=? ORDER BY created_at", (run_id,)
            )
        ]

    # -- checkpoints ------------------------------------------------------

    def save_checkpoint(self, checkpoint: Checkpoint) -> Checkpoint:
        with self._tx() as c:
            existing = c.execute(
                "SELECT seq FROM checkpoints WHERE checkpoint_id=?",
                (checkpoint.checkpoint_id,),
            ).fetchone()
            if existing is None:
                row = c.execute(
                    "SELECT COALESCE(MAX(seq),0) AS s FROM checkpoints"
                ).fetchone()
                seq = int(row["s"] or 0) + 1
            else:
                # checkpoint_id is a content hash, so the same snapshot can be
                # captured twice. It keeps its original write position: a
                # re-saved old snapshot must never become "latest".
                seq = int(existing["seq"])
            c.execute(
                "INSERT INTO checkpoints(checkpoint_id,trial_id,run_id,attempt,env_digest,"
                "manifest_hash,kind,state_json,workspace_json,resume_mode,created_at,seq) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(checkpoint_id) DO UPDATE SET "
                "trial_id=excluded.trial_id, run_id=excluded.run_id, "
                "attempt=excluded.attempt, env_digest=excluded.env_digest, "
                "manifest_hash=excluded.manifest_hash, kind=excluded.kind, "
                "state_json=excluded.state_json, workspace_json=excluded.workspace_json, "
                "resume_mode=excluded.resume_mode, created_at=excluded.created_at",
                (
                    checkpoint.checkpoint_id,
                    checkpoint.trial_id,
                    checkpoint.run_id,
                    checkpoint.attempt,
                    checkpoint.env_digest,
                    checkpoint.manifest_hash,
                    checkpoint.kind,
                    canonical_json(checkpoint.state),
                    canonical_json(checkpoint.workspace),
                    checkpoint.resume_mode,
                    checkpoint.created_at,
                    seq,
                ),
            )
        return checkpoint

    def latest_checkpoint(self, trial_id: str) -> Optional[Checkpoint]:
        # "Latest" is last written (seq), not latest wall-clock reading: the
        # host clock can step backwards between two captures.
        row = self._one(
            "SELECT * FROM checkpoints WHERE trial_id=? ORDER BY seq DESC LIMIT 1",
            (trial_id,),
        )
        if row is None:
            return None
        return Checkpoint.from_dict(
            {
                "checkpoint_id": row["checkpoint_id"],
                "trial_id": row["trial_id"],
                "run_id": row["run_id"],
                "attempt": row["attempt"],
                "env_digest": row["env_digest"],
                "manifest_hash": row["manifest_hash"],
                "kind": row["kind"],
                "state": json.loads(row["state_json"] or "{}"),
                "workspace": json.loads(row["workspace_json"] or "{}"),
                "resume_mode": row["resume_mode"],
                "created_at": row["created_at"],
            }
        )

    def list_checkpoints(self, run_id: str) -> list[Checkpoint]:
        return [
            Checkpoint.from_dict(
                {
                    "checkpoint_id": r["checkpoint_id"],
                    "trial_id": r["trial_id"],
                    "run_id": r["run_id"],
                    "attempt": r["attempt"],
                    "env_digest": r["env_digest"],
                    "manifest_hash": r["manifest_hash"],
                    "kind": r["kind"],
                    "state": json.loads(r["state_json"] or "{}"),
                    "workspace": json.loads(r["workspace_json"] or "{}"),
                    "resume_mode": r["resume_mode"],
                    "created_at": r["created_at"],
                }
            )
            for r in self._all(
                "SELECT * FROM checkpoints WHERE run_id=? ORDER BY seq", (run_id,)
            )
        ]

    # -- artifacts --------------------------------------------------------

    def record_artifact(
        self, run_id: str, artifact: Artifact, *, kind: str = "artifact", name: str | None = None
    ) -> Artifact:
        with self._tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO artifacts(sha256,name,size,media_type,created_at) "
                "VALUES(?,?,?,?,?)",
                (
                    artifact.sha256,
                    artifact.name,
                    artifact.size,
                    artifact.media_type,
                    artifact.created_at,
                ),
            )
            c.execute(
                "INSERT OR REPLACE INTO run_artifacts(run_id,sha256,name,kind) VALUES(?,?,?,?)",
                (run_id, artifact.sha256, name or artifact.name, kind),
            )
        return artifact

    def list_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        """Artifacts this run recorded, each under the name *this run* gave it.

        ``artifacts`` is a global content-addressed index: one row per sha256,
        named after the first run that stored those bytes. The per-run name (and
        kind) live in ``run_artifacts``, so two runs that store identical bytes
        under different trial paths each read their own name back.
        """
        rows = self._all(
            "SELECT a.sha256,r.name,a.size,a.media_type,a.created_at,r.kind "
            "FROM run_artifacts r JOIN artifacts a ON a.sha256=r.sha256 "
            "WHERE r.run_id=? ORDER BY r.name",
            (run_id,),
        )
        return [dict(r) for r in rows]

    def artifact_usage(self) -> dict[str, set[str]]:
        """Map sha256 -> run ids that reference it (retention refcount)."""
        usage: dict[str, set[str]] = {}
        for row in self._all("SELECT sha256,run_id FROM run_artifacts"):
            usage.setdefault(row["sha256"], set()).add(row["run_id"])
        return usage

    def artifact_referenced(self, sha256: str) -> bool:
        return (
            self._one(
                "SELECT 1 FROM run_artifacts WHERE sha256=? LIMIT 1", (sha256,)
            )
            is not None
        )

    def artifact_rows(self) -> list[dict[str, Any]]:
        """Every artifact row with its live reference count."""
        rows = self._all(
            "SELECT a.sha256,a.name,a.size,a.media_type,a.created_at,"
            "COUNT(ra.run_id) AS refs "
            "FROM artifacts a LEFT JOIN run_artifacts ra ON ra.sha256=a.sha256 "
            "GROUP BY a.sha256"
        )
        return [dict(r) for r in rows]

    def delete_artifacts(self, shas: list[str]) -> int:
        """Delete index rows that no surviving run references."""
        removed = 0
        with self._tx() as c:
            for sha in shas:
                removed += c.execute(
                    "DELETE FROM artifacts WHERE sha256=? AND NOT EXISTS ("
                    "SELECT 1 FROM run_artifacts WHERE run_artifacts.sha256=?)",
                    (sha, sha),
                ).rowcount
        return removed

    def get_artifact(self, run_id: str, sha256: str) -> dict[str, Any]:
        # Same attribution rule as list_artifacts: the name a run sees is the one
        # that run recorded, not the first name the blob was ever stored under.
        row = self._one(
            "SELECT a.sha256,r.name,a.size,a.media_type,a.created_at,r.kind "
            "FROM run_artifacts r JOIN artifacts a ON a.sha256=r.sha256 "
            "WHERE r.run_id=? AND r.sha256=? ORDER BY r.name",
            (run_id, sha256),
        )
        if row is None:
            raise NotFound(f"artifact not found: {sha256}")
        return dict(row)

    # -- sandbox groups ---------------------------------------------------

    def save_group(self, group: SandboxGroupRecord) -> SandboxGroupRecord:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO sandbox_groups(group_id,run_id,trial_id,recipe_id,node_id,"
                "purpose,state,driver,stats_json,created_at,destroyed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    group.group_id,
                    group.run_id,
                    group.trial_id,
                    group.recipe_id,
                    group.node_id,
                    group.purpose,
                    group.state,
                    group.driver,
                    canonical_json(group.stats),
                    group.created_at,
                    group.destroyed_at,
                ),
            )
        return group

    def list_groups(self, run_id: str) -> list[SandboxGroupRecord]:
        return [
            SandboxGroupRecord(
                group_id=r["group_id"],
                run_id=r["run_id"],
                trial_id=r["trial_id"],
                recipe_id=r["recipe_id"],
                node_id=r["node_id"],
                purpose=r["purpose"],
                state=r["state"],
                driver=r["driver"],
                stats=json.loads(r["stats_json"] or "{}"),
                created_at=r["created_at"],
                destroyed_at=r["destroyed_at"],
            )
            for r in self._all(
                "SELECT * FROM sandbox_groups WHERE run_id=? ORDER BY created_at", (run_id,)
            )
        ]

    def list_all_groups(self) -> list[SandboxGroupRecord]:
        return [
            SandboxGroupRecord(
                group_id=r["group_id"],
                run_id=r["run_id"],
                trial_id=r["trial_id"],
                recipe_id=r["recipe_id"],
                node_id=r["node_id"],
                purpose=r["purpose"],
                state=r["state"],
                driver=r["driver"],
                stats=json.loads(r["stats_json"] or "{}"),
                created_at=r["created_at"],
                destroyed_at=r["destroyed_at"],
            )
            for r in self._all("SELECT * FROM sandbox_groups ORDER BY created_at")
        ]

    # -- idempotency ------------------------------------------------------

    def get_idempotent(self, key: str, scope: str, request_hash: str) -> Optional[dict[str, Any]]:
        row = self._one(
            "SELECT * FROM idempotency WHERE key=? AND scope=?", (key, scope)
        )
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise Conflict(
                "Idempotency-Key was already used with a different request body"
            )
        return {
            "status_code": row["status_code"],
            "body": json.loads(row["response_json"]),
        }

    def save_idempotent(
        self,
        key: str,
        scope: str,
        request_hash: str,
        response: dict[str, Any],
        *,
        status_code: int = 200,
    ) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO idempotency(key,scope,request_hash,response_json,status_code,"
                "created_at) VALUES(?,?,?,?,?,?)",
                (key, scope, request_hash, canonical_json(response), status_code, now()),
            )

    # -- agents / proposals ----------------------------------------------

    def save_agent_run(self, agent: AgentRun) -> AgentRun:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO agent_runs(agent_run_id,project_id,kind,status,spec_name,"
                "spec_version,model,steps_json,prompt_tokens,completion_tokens,cost_usd,proposal_id,"
                "trace_sha,error,created_at,finished_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    agent.agent_run_id,
                    agent.project_id,
                    agent.kind,
                    agent.status.value,
                    agent.spec_name,
                    agent.spec_version,
                    agent.model,
                    canonical_json([s.to_dict() for s in agent.steps]),
                    agent.prompt_tokens,
                    agent.completion_tokens,
                    agent.cost_usd,
                    agent.proposal_id,
                    agent.trace_sha,
                    agent.error,
                    agent.created_at,
                    agent.finished_at,
                ),
            )
        return agent

    def get_agent_run(self, agent_run_id: str) -> AgentRun:
        row = self._one("SELECT * FROM agent_runs WHERE agent_run_id=?", (agent_run_id,))
        if row is None:
            raise NotFound(f"agent run not found: {agent_run_id}")
        from benchy.domain import AgentStep
        from benchy.states import AgentRunStatus

        return AgentRun(
            agent_run_id=row["agent_run_id"],
            project_id=row["project_id"],
            kind=row["kind"],
            status=AgentRunStatus(row["status"]),
            spec_name=row["spec_name"],
            spec_version=row["spec_version"],
            model=row["model"],
            steps=[AgentStep.from_dict(x) for x in json.loads(row["steps_json"] or "[]")],
            prompt_tokens=row["prompt_tokens"],
            completion_tokens=row["completion_tokens"],
            cost_usd=row["cost_usd"],
            proposal_id=row["proposal_id"],
            trace_sha=row["trace_sha"],
            error=row["error"],
            created_at=row["created_at"],
            finished_at=row["finished_at"],
        )

    def list_agent_runs(self, project_id: str) -> list[AgentRun]:
        rows = self._all(
            "SELECT agent_run_id FROM agent_runs WHERE project_id=? ORDER BY created_at DESC",
            (project_id,),
        )
        return [self.get_agent_run(r["agent_run_id"]) for r in rows]

    def save_proposal(self, proposal: Proposal) -> Proposal:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO proposals(proposal_id,agent_run_id,kind,payload_json,"
                "confidence,evidence_json,unresolved_json,status,idempotency_key,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (
                    proposal.proposal_id,
                    proposal.agent_run_id,
                    proposal.kind,
                    canonical_json(proposal.payload),
                    proposal.confidence,
                    canonical_json(proposal.evidence),
                    canonical_json(proposal.unresolved),
                    proposal.status,
                    proposal.idempotency_key,
                    proposal.created_at,
                ),
            )
        return proposal

    def get_proposal(self, proposal_id: str) -> Proposal:
        row = self._one("SELECT * FROM proposals WHERE proposal_id=?", (proposal_id,))
        if row is None:
            raise NotFound(f"proposal not found: {proposal_id}")
        return Proposal.from_dict(
            {
                "proposal_id": row["proposal_id"],
                "agent_run_id": row["agent_run_id"],
                "kind": row["kind"],
                "payload": json.loads(row["payload_json"]),
                "confidence": row["confidence"],
                "evidence": json.loads(row["evidence_json"] or "[]"),
                "unresolved": json.loads(row["unresolved_json"] or "[]"),
                "status": row["status"],
                "idempotency_key": row["idempotency_key"],
                "created_at": row["created_at"],
            }
        )

    def set_proposal_status(self, proposal_id: str, status: str) -> None:
        with self._tx() as c:
            c.execute("UPDATE proposals SET status=? WHERE proposal_id=?", (status, proposal_id))

    # -- assistant incidents ---------------------------------------------

    def save_assistant_incident(self, incident: AssistantIncident) -> AssistantIncident:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO assistant_incidents(incident_id,project_id,run_id,"
                "trial_id,task_id,status,mode,request_json,assistant_json,context_json,"
                "context_summary_json,diagnosis_json,filtered_actions_json,agent_run_id,"
                "trace_sha,error,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    incident.incident_id,
                    incident.project_id,
                    incident.run_id,
                    incident.trial_id,
                    incident.task_id,
                    incident.status,
                    incident.mode,
                    canonical_json(incident.request),
                    canonical_json(incident.assistant),
                    canonical_json(incident.context),
                    canonical_json(incident.context_summary),
                    canonical_json(incident.diagnosis),
                    canonical_json(incident.filtered_actions),
                    incident.agent_run_id,
                    incident.trace_sha,
                    incident.error,
                    incident.created_at,
                ),
            )
        return incident

    def _assistant_incident_row(self, row: sqlite3.Row) -> AssistantIncident:
        return AssistantIncident.from_dict(
            {
                "incident_id": row["incident_id"],
                "project_id": row["project_id"],
                "run_id": row["run_id"],
                "trial_id": row["trial_id"],
                "task_id": row["task_id"],
                "status": row["status"],
                "mode": row["mode"],
                "request": json.loads(row["request_json"] or "{}"),
                "assistant": json.loads(row["assistant_json"] or "{}"),
                "context": json.loads(row["context_json"] or "{}"),
                "context_summary": json.loads(row["context_summary_json"] or "{}"),
                "diagnosis": json.loads(row["diagnosis_json"] or "{}"),
                "filtered_actions": json.loads(row["filtered_actions_json"] or "[]"),
                "agent_run_id": row["agent_run_id"],
                "trace_sha": row["trace_sha"],
                "error": row["error"],
                "created_at": row["created_at"],
            }
        )

    def get_assistant_incident(self, incident_id: str) -> AssistantIncident:
        row = self._one(
            "SELECT * FROM assistant_incidents WHERE incident_id=?", (incident_id,)
        )
        if row is None:
            raise NotFound(f"assistant incident not found: {incident_id}")
        return self._assistant_incident_row(row)

    def list_assistant_incidents(
        self,
        *,
        project_id: str | None = None,
        run_id: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> list[AssistantIncident]:
        sql = "SELECT * FROM assistant_incidents WHERE 1=1"
        params: list[Any] = []
        if project_id:
            sql += " AND project_id=?"
            params.append(project_id)
        if run_id:
            sql += " AND run_id=?"
            params.append(run_id)
        if cursor:
            sql += " AND created_at < ?"
            params.append(float(cursor))
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(int(limit))
        return [self._assistant_incident_row(row) for row in self._all(sql, params)]

    # -- settings KV ------------------------------------------------------

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._one("SELECT value_json FROM settings_kv WHERE key=?", (key,))
        return json.loads(row["value_json"]) if row else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO settings_kv(key,value_json) VALUES(?,?)",
                (key, canonical_json(value)),
            )

    # -- guided setup sessions --------------------------------------------

    def save_setup_session(self, session: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO setup_sessions(session_id,project_id,status,"
                "created_at,updated_at,request_json,selection_json,result_json,"
                "error_json,source_id,harness_manifest_id,agent_run_id,run_id,start_key) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    session["session_id"],
                    session["project_id"],
                    session["status"],
                    session["created_at"],
                    session["updated_at"],
                    canonical_json(session.get("request") or {}),
                    canonical_json(session.get("selection") or {}),
                    canonical_json(session.get("result") or {}),
                    canonical_json(session.get("error") or {}),
                    session.get("source_id") or "",
                    session.get("harness_manifest_id") or "",
                    session.get("agent_run_id") or "",
                    session.get("run_id") or "",
                    session.get("start_key") or "",
                ),
            )
        return session

    @staticmethod
    def _setup_session_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "session_id": row["session_id"],
            "project_id": row["project_id"],
            "status": row["status"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "request": json.loads(row["request_json"] or "{}"),
            "selection": json.loads(row["selection_json"] or "{}"),
            "result": json.loads(row["result_json"] or "{}"),
            "error": json.loads(row["error_json"] or "{}"),
            "source_id": row["source_id"],
            "harness_manifest_id": row["harness_manifest_id"],
            "agent_run_id": row["agent_run_id"],
            "run_id": row["run_id"],
            "start_key": row["start_key"],
        }

    def get_setup_session(self, session_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM setup_sessions WHERE session_id=?", (session_id,))
        if row is None:
            raise NotFound(f"setup session not found: {session_id}")
        return self._setup_session_row(row)

    def list_setup_sessions(
        self,
        project_id: str | None = None,
        *,
        limit: int = 50,
        cursor: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM setup_sessions"
        clauses: list[str] = []
        params: list[Any] = []
        if project_id:
            clauses.append("project_id=?")
            params.append(project_id)
        if cursor:
            try:
                clauses.append("created_at < ?")
                params.append(float(cursor))
            except (TypeError, ValueError):
                pass
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        return [self._setup_session_row(row) for row in self._all(sql, params)]

    # -- guided setup jobs ------------------------------------------------

    @staticmethod
    def _setup_job_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "session_id": row["session_id"],
            "project_id": row["project_id"],
            "status": row["status"],
            "phase": row["phase"],
            "phase_detail": row["phase_detail"],
            "reason": row["reason"],
            "attempt": int(row["attempt"] or 0),
            "max_attempts": int(row["max_attempts"] or 2),
            "cancel_requested": bool(row["cancel_requested"]),
            "cancel_reason": row["cancel_reason"],
            "holder_id": row["holder_id"],
            "lease_expires_at": row["lease_expires_at"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "error": json.loads(row["error_json"] or "{}"),
            "result": json.loads(row["result_json"] or "{}"),
            "phases": json.loads(row["phases_json"] or "[]"),
        }

    def save_setup_job(self, job: dict[str, Any]) -> dict[str, Any]:
        # seq is insert-only: it records where the job sits in the session
        # history, so re-saving an existing job must not move it to the end.
        # For the same reason this is an UPDATE, not INSERT OR REPLACE.
        with self._tx() as c:
            existing = c.execute(
                "SELECT seq FROM setup_jobs WHERE job_id=?", (job["job_id"],)
            ).fetchone()
            if existing is None:
                seq = (
                    int(
                        c.execute(
                            "SELECT COALESCE(MAX(seq),0) AS s FROM setup_jobs"
                        ).fetchone()["s"]
                    )
                    + 1
                )
            else:
                seq = int(existing["seq"])
            c.execute(
                "INSERT INTO setup_jobs(job_id,session_id,project_id,status,"
                "phase,phase_detail,reason,attempt,max_attempts,cancel_requested,cancel_reason,"
                "holder_id,lease_expires_at,created_at,updated_at,started_at,finished_at,"
                "error_json,result_json,phases_json,seq) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(job_id) DO UPDATE SET "
                "session_id=excluded.session_id, project_id=excluded.project_id, "
                "status=excluded.status, phase=excluded.phase, "
                "phase_detail=excluded.phase_detail, reason=excluded.reason, "
                "attempt=excluded.attempt, max_attempts=excluded.max_attempts, "
                "cancel_requested=excluded.cancel_requested, "
                "cancel_reason=excluded.cancel_reason, holder_id=excluded.holder_id, "
                "lease_expires_at=excluded.lease_expires_at, "
                "created_at=excluded.created_at, updated_at=excluded.updated_at, "
                "started_at=excluded.started_at, finished_at=excluded.finished_at, "
                "error_json=excluded.error_json, result_json=excluded.result_json, "
                "phases_json=excluded.phases_json",
                (
                    job["job_id"],
                    job["session_id"],
                    job["project_id"],
                    job["status"],
                    job.get("phase") or "queued",
                    job.get("phase_detail") or "",
                    job.get("reason") or "",
                    int(job.get("attempt") or 0),
                    int(job.get("max_attempts") or 2),
                    1 if job.get("cancel_requested") else 0,
                    job.get("cancel_reason") or "",
                    job.get("holder_id") or "",
                    job.get("lease_expires_at"),
                    job["created_at"],
                    job.get("updated_at") or now(),
                    job.get("started_at"),
                    job.get("finished_at"),
                    canonical_json(job.get("error") or {}),
                    canonical_json(job.get("result") or {}),
                    canonical_json(job.get("phases") or []),
                    seq,
                ),
            )
        self._notify()
        return job

    def create_setup_job(self, job: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Insert a job unless the session already has an active one.

        The partial unique index makes this atomic across API processes; the
        second caller receives the existing job and ``created=False``. ``seq``
        is allocated inside the same write transaction, so it is the job's
        position in the session history and never depends on the wall clock.
        """
        with self._tx() as c:
            row = c.execute(
                "SELECT * FROM setup_jobs WHERE session_id=? "
                "AND status IN ('queued','running') ORDER BY seq LIMIT 1",
                (job["session_id"],),
            ).fetchone()
            if row is not None:
                return self._setup_job_row(row), False
            seq = (
                int(
                    c.execute(
                        "SELECT COALESCE(MAX(seq),0) AS s FROM setup_jobs"
                    ).fetchone()["s"]
                )
                + 1
            )
            try:
                c.execute(
                    "INSERT INTO setup_jobs(job_id,session_id,project_id,status,phase,"
                    "phase_detail,reason,attempt,max_attempts,cancel_requested,cancel_reason,"
                    "holder_id,lease_expires_at,created_at,updated_at,started_at,"
                    "finished_at,error_json,result_json,phases_json,seq) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        job["job_id"],
                        job["session_id"],
                        job["project_id"],
                        job.get("status") or "queued",
                        job.get("phase") or "queued",
                        job.get("phase_detail") or "",
                        job.get("reason") or "",
                        int(job.get("attempt") or 0),
                        int(job.get("max_attempts") or 2),
                        1 if job.get("cancel_requested") else 0,
                        job.get("cancel_reason") or "",
                        job.get("holder_id") or "",
                        job.get("lease_expires_at"),
                        job["created_at"],
                        job.get("updated_at") or job["created_at"],
                        job.get("started_at"),
                        job.get("finished_at"),
                        canonical_json(job.get("error") or {}),
                        canonical_json(job.get("result") or {}),
                        canonical_json(job.get("phases") or []),
                        seq,
                    ),
                )
            except sqlite3.IntegrityError:
                row = c.execute(
                    "SELECT * FROM setup_jobs WHERE session_id=? "
                    "AND status IN ('queued','running') ORDER BY seq LIMIT 1",
                    (job["session_id"],),
                ).fetchone()
                if row is None:
                    raise
                return self._setup_job_row(row), False
        self._notify()
        return self.get_setup_job(job["job_id"]), True

    def get_setup_job(self, job_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM setup_jobs WHERE job_id=?", (job_id,))
        if row is None:
            raise NotFound(f"setup job not found: {job_id}")
        return self._setup_job_row(row)

    def get_setup_job_for_session(
        self, session_id: str, *, active_only: bool = False
    ) -> Optional[dict[str, Any]]:
        """The session's current setup job.

        Ordered by ``seq`` (the insert-time write order), not ``created_at``: the
        wall clock can step backwards between a cancel and its retry, and asking
        the clock which job is current then reported the cancelled job for a
        retry that had created a second one. A session has at most one active job
        and it is always the last one inserted, so write order also makes the
        active job win.
        """
        sql = "SELECT * FROM setup_jobs WHERE session_id=?"
        if active_only:
            sql += " AND status IN ('queued','running')"
        sql += " ORDER BY seq DESC LIMIT 1"
        row = self._one(sql, (session_id,))
        return self._setup_job_row(row) if row is not None else None

    def list_setup_jobs(
        self,
        *,
        session_id: Optional[str] = None,
        status: Optional[str] = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM setup_jobs"
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id=?")
            params.append(session_id)
        if status:
            clauses.append("status=?")
            params.append(status)
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at DESC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        return [self._setup_job_row(row) for row in self._all(sql, params)]

    def delete_setup_session(self, session_id: str) -> bool:
        """Hard-delete one setup session row. Jobs are removed separately."""
        with self._tx() as c:
            cur = c.execute("DELETE FROM setup_sessions WHERE session_id=?", (session_id,))
        self._notify()
        return cur.rowcount > 0

    def delete_setup_jobs(self, session_id: str) -> int:
        """Delete every durable job row for a session, including terminal ones."""
        with self._tx() as c:
            cur = c.execute("DELETE FROM setup_jobs WHERE session_id=?", (session_id,))
        self._notify()
        return int(cur.rowcount or 0)

    def record_setup_session_deletion(
        self,
        session_id: str,
        *,
        project_id: str,
        actor: Optional[dict[str, Any]] = None,
        deleted_at: Optional[float] = None,
    ) -> dict[str, Any]:
        """Keep an idempotency tombstone after a hard delete."""
        ts = float(deleted_at if deleted_at is not None else now())
        with self._tx() as c:
            c.execute(
                "INSERT OR IGNORE INTO setup_session_deletions"
                "(session_id,project_id,deleted_at,actor_json) VALUES(?,?,?,?)",
                (session_id, project_id, ts, canonical_json(actor or {})),
            )
        self._notify()
        return {
            "session_id": session_id,
            "project_id": project_id,
            "deleted_at": ts,
            "actor": dict(actor or {}),
        }

    def get_setup_session_deletion(self, session_id: str) -> Optional[dict[str, Any]]:
        row = self._one(
            "SELECT * FROM setup_session_deletions WHERE session_id=?", (session_id,)
        )
        if row is None:
            return None
        return {
            "session_id": row["session_id"],
            "project_id": row["project_id"],
            "deleted_at": row["deleted_at"],
            "actor": json.loads(row["actor_json"] or "{}"),
        }

    def setup_sessions_using_endpoint(
        self, endpoint_id: str, *, exclude_session: str = ""
    ) -> list[str]:
        """Session ids whose saved selection names this endpoint.

        Used before deleting a session-owned endpoint so a duplicate or a
        second session that shares it is never broken.
        """
        if not endpoint_id:
            return []
        found: list[str] = []
        for row in self._all("SELECT session_id,selection_json FROM setup_sessions"):
            if row["session_id"] == exclude_session:
                continue
            try:
                selection = json.loads(row["selection_json"] or "{}")
            except ValueError:
                continue
            model = selection.get("model") or {}
            if str(model.get("endpoint_id") or "") == endpoint_id:
                found.append(row["session_id"])
        return found

    def setup_sessions_using_key_ref(
        self, key_ref: str, *, exclude_session: str = ""
    ) -> list[str]:
        """Session ids whose saved model selection still references a secret."""
        if not key_ref:
            return []
        found: list[str] = []
        for row in self._all("SELECT session_id,selection_json FROM setup_sessions"):
            if row["session_id"] == exclude_session:
                continue
            try:
                selection = json.loads(row["selection_json"] or "{}")
            except ValueError:
                continue
            model = selection.get("model") or {}
            if str(model.get("api_key_ref") or "") == key_ref:
                found.append(row["session_id"])
        return found

    def endpoints_using_key_ref(self, key_ref: str) -> list[str]:
        if not key_ref:
            return []
        return [
            row["endpoint_id"]
            for row in self._all(
                "SELECT endpoint_id FROM endpoints WHERE api_key_ref=?", (key_ref,)
            )
        ]

    def delete_endpoint(self, endpoint_id: str) -> bool:
        """Delete a session-owned endpoint row; never call for a shared one."""
        with self._tx() as c:
            cur = c.execute("DELETE FROM endpoints WHERE endpoint_id=?", (endpoint_id,))
        self._notify()
        return cur.rowcount > 0

    def claim_next_setup_job(
        self, *, holder_id: str, ttl_s: int = 60
    ) -> Optional[dict[str, Any]]:
        with self._tx() as c:
            row = c.execute(
                "SELECT * FROM setup_jobs WHERE status='queued' AND cancel_requested=0 "
                "ORDER BY created_at, job_id LIMIT 1"
            ).fetchone()
            if row is None:
                return None
            job = self._setup_job_row(row)
            ts = now()
            attempt = job["attempt"] + 1
            c.execute(
                "UPDATE setup_jobs SET status='running', attempt=?, holder_id=?, "
                "lease_expires_at=?, started_at=COALESCE(started_at, ?), updated_at=? "
                "WHERE job_id=? AND status='queued'",
                (attempt, holder_id, ts + ttl_s, ts, ts, job["job_id"]),
            )
        self._notify()
        return self.get_setup_job(job["job_id"])

    def heartbeat_setup_job(
        self, job_id: str, *, holder_id: str, ttl_s: int = 60
    ) -> bool:
        with self._tx() as c:
            cur = c.execute(
                "UPDATE setup_jobs SET lease_expires_at=?, updated_at=? "
                "WHERE job_id=? AND status='running' AND holder_id=?",
                (now() + ttl_s, now(), job_id, holder_id),
            )
            return cur.rowcount > 0

    def set_setup_job_phase(
        self,
        job_id: str,
        phase: str,
        detail: str = "",
        *,
        holder_id: str = "",
    ) -> Optional[dict[str, Any]]:
        """Record a phase transition, appending durable history.

        Returns ``None`` when the caller no longer owns a running job, so a
        stale worker cannot overwrite a requeued or cancelled job.
        """
        with self._tx() as c:
            row = c.execute("SELECT * FROM setup_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise NotFound(f"setup job not found: {job_id}")
            job = self._setup_job_row(row)
            if job["status"] != "running":
                return None
            if holder_id and job["holder_id"] != holder_id:
                return None
            ts = now()
            history = list(job["phases"])
            if not history or history[-1].get("phase") != phase:
                history.append({"phase": phase, "at": ts, "detail": detail})
            else:
                history[-1] = {"phase": phase, "at": history[-1].get("at", ts), "detail": detail}
            c.execute(
                "UPDATE setup_jobs SET phase=?, phase_detail=?, phases_json=?, updated_at=? "
                "WHERE job_id=?",
                (phase, detail, canonical_json(history), ts, job_id),
            )
        self._notify()
        return self.get_setup_job(job_id)

    def finish_setup_job(
        self,
        job_id: str,
        status: str,
        *,
        phase: str = "",
        detail: str = "",
        error: Optional[dict[str, Any]] = None,
        result: Optional[dict[str, Any]] = None,
        holder_id: str = "",
    ) -> dict[str, Any]:
        with self._tx() as c:
            row = c.execute("SELECT * FROM setup_jobs WHERE job_id=?", (job_id,)).fetchone()
            if row is None:
                raise NotFound(f"setup job not found: {job_id}")
            job = self._setup_job_row(row)
            if holder_id and job["holder_id"] and job["holder_id"] != holder_id:
                return job
            ts = now()
            history = list(job["phases"])
            if phase and (not history or history[-1].get("phase") != phase):
                history.append({"phase": phase, "at": ts, "detail": detail or status})
            c.execute(
                "UPDATE setup_jobs SET status=?, phase=?, phase_detail=?, phases_json=?, "
                "finished_at=?, updated_at=?, error_json=?, result_json=?, "
                "lease_expires_at=NULL WHERE job_id=?",
                (
                    status,
                    phase or job["phase"],
                    detail or job["phase_detail"],
                    canonical_json(history),
                    ts,
                    ts,
                    canonical_json(error or {}),
                    canonical_json(result or {}),
                    job_id,
                ),
            )
        self._notify()
        return self.get_setup_job(job_id)

    def request_setup_cancel(
        self, session_id: str, *, reason: str = "cancelled by user"
    ) -> Optional[dict[str, Any]]:
        with self._tx() as c:
            row = c.execute(
                "SELECT * FROM setup_jobs WHERE session_id=? "
                "AND status IN ('queued','running') ORDER BY created_at LIMIT 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            job = self._setup_job_row(row)
            ts = now()
            history = list(job["phases"])
            if job["status"] == "queued":
                history.append({"phase": "cancelled", "at": ts, "detail": reason})
                c.execute(
                    "UPDATE setup_jobs SET status='cancelled', phase='cancelled', "
                    "phase_detail=?, cancel_requested=1, cancel_reason=?, phases_json=?, "
                    "finished_at=?, updated_at=?, error_json=? WHERE job_id=?",
                    (
                        reason,
                        reason,
                        canonical_json(history),
                        ts,
                        ts,
                        canonical_json(
                            {
                                "code": "SETUP_CANCELLED",
                                "title": "Setup cancelled",
                                "status": 409,
                                "detail": reason,
                                "fields": {},
                                "at": ts,
                            }
                        ),
                        job["job_id"],
                    ),
                )
            else:
                c.execute(
                    "UPDATE setup_jobs SET cancel_requested=1, cancel_reason=?, updated_at=? "
                    "WHERE job_id=?",
                    (reason, ts, job["job_id"]),
                )
        self._notify()
        return self.get_setup_job(job["job_id"])

    def recover_setup_jobs(self, *, holder_id: str = "") -> list[dict[str, Any]]:
        """Requeue or fail jobs whose worker died; never run them twice."""
        ts = now()
        outcomes: list[dict[str, Any]] = []
        holder_clause = " OR (holder_id!='' AND holder_id=?)" if holder_id else ""
        params: list[Any] = [ts]
        if holder_id:
            params.append(holder_id)
        with self._tx() as c:
            rows = c.execute(
                "SELECT * FROM setup_jobs WHERE status='running' AND "
                "(lease_expires_at IS NULL OR lease_expires_at < ?" + holder_clause + ") "
                "ORDER BY created_at",
                tuple(params),
            ).fetchall()
            for row in rows:
                job = self._setup_job_row(row)
                history = list(job["phases"])
                if job["attempt"] >= job["max_attempts"]:
                    detail = (
                        "the setup worker stopped before finishing; "
                        f"retry budget exhausted after {job['attempt']} attempt(s)"
                    )
                    history.append({"phase": "failed", "at": ts, "detail": detail})
                    c.execute(
                        "UPDATE setup_jobs SET status='failed', phase='failed', "
                        "phase_detail=?, phases_json=?, holder_id='', lease_expires_at=NULL, "
                        "finished_at=?, updated_at=?, error_json=? WHERE job_id=?",
                        (
                            detail,
                            canonical_json(history),
                            ts,
                            ts,
                            canonical_json(
                                {
                                    "code": "SETUP_JOB_LOST",
                                    "title": "Setup worker stopped",
                                    "status": 500,
                                    "detail": detail,
                                    "fields": {},
                                    "at": ts,
                                }
                            ),
                            job["job_id"],
                        ),
                    )
                    outcomes.append(
                        {
                            "job_id": job["job_id"],
                            "session_id": job["session_id"],
                            "outcome": "failed",
                            "attempts": job["attempt"],
                            "detail": detail,
                        }
                    )
                else:
                    history.append(
                        {
                            "phase": "queued",
                            "at": ts,
                            "detail": "requeued after the setup worker stopped",
                        }
                    )
                    c.execute(
                        "UPDATE setup_jobs SET status='queued', phase='queued', "
                        "phase_detail=?, phases_json=?, holder_id='', lease_expires_at=NULL, "
                        "updated_at=? WHERE job_id=?",
                        (
                            "requeued after the setup worker stopped",
                            canonical_json(history),
                            ts,
                            job["job_id"],
                        ),
                    )
                    outcomes.append(
                        {
                            "job_id": job["job_id"],
                            "session_id": job["session_id"],
                            "outcome": "requeued",
                            "attempts": job["attempt"],
                            "detail": "",
                        }
                    )
        if outcomes:
            self._notify()
        return outcomes

    # -- node registry / placements ---------------------------------------
    # The scheduler owns placement; these tables make the NodeManager's
    # facts durable so drain/preempt/autoscale survive across CLI invocations
    # and processes. They intentionally store plain mappings (nodes.py owns
    # the dataclasses) to keep store.py import-cycle free.

    def save_node(self, node: dict[str, Any]) -> dict[str, Any]:
        ts = now()
        with self._tx() as c:
            c.execute(
                "INSERT INTO nodes(node_id,kind,endpoint,labels_json,capacity_json,"
                "allocatable_json,status,last_heartbeat,agent_version,"
                "cost_per_hour_usd,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET kind=excluded.kind,"
                "endpoint=excluded.endpoint,labels_json=excluded.labels_json,"
                "capacity_json=excluded.capacity_json,"
                "allocatable_json=excluded.allocatable_json,status=excluded.status,"
                "last_heartbeat=excluded.last_heartbeat,"
                "agent_version=excluded.agent_version,"
                "cost_per_hour_usd=excluded.cost_per_hour_usd,"
                "updated_at=excluded.updated_at",
                (
                    str(node.get("node_id", "")),
                    str(node.get("kind", "local")),
                    str(node.get("endpoint", "")),
                    canonical_json(dict(node.get("labels") or {})),
                    canonical_json(dict(node.get("capacity") or {})),
                    canonical_json(dict(node.get("allocatable") or {})),
                    str(node.get("status", "ready")),
                    float(node.get("last_heartbeat") or ts),
                    str(node.get("agent_version", "1")),
                    float(node.get("cost_per_hour_usd") or 0.0),
                    ts,
                    ts,
                ),
            )
        return self.get_node(str(node.get("node_id", "")))

    def get_node(self, node_id: str) -> dict[str, Any]:
        row = self._one("SELECT * FROM nodes WHERE node_id=?", (node_id,))
        if row is None:
            raise NotFound(f"node not found: {node_id}")
        return self._node_row(row)

    def list_nodes(self) -> list[dict[str, Any]]:
        return [self._node_row(row) for row in self._all("SELECT * FROM nodes ORDER BY node_id")]

    def delete_node(self, node_id: str) -> None:
        with self._tx() as c:
            c.execute("DELETE FROM nodes WHERE node_id=?", (node_id,))

    @staticmethod
    def _node_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "node_id": row["node_id"],
            "kind": row["kind"],
            "endpoint": row["endpoint"],
            "labels": json.loads(row["labels_json"] or "{}"),
            "capacity": json.loads(row["capacity_json"] or "{}"),
            "allocatable": json.loads(row["allocatable_json"] or "{}"),
            "status": row["status"],
            "last_heartbeat": row["last_heartbeat"],
            "agent_version": row["agent_version"],
            "cost_per_hour_usd": row["cost_per_hour_usd"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def save_placement(self, placement: dict[str, Any]) -> dict[str, Any]:
        with self._tx() as c:
            c.execute(
                "INSERT INTO node_placements(placement_id,node_id,run_id,trial_id,"
                "resources_json,reserved_at,released_at,status) "
                "VALUES(?,?,?,?,?,?,?,?) "
                "ON CONFLICT(placement_id) DO UPDATE SET node_id=excluded.node_id,"
                "run_id=excluded.run_id,trial_id=excluded.trial_id,"
                "resources_json=excluded.resources_json,"
                "reserved_at=excluded.reserved_at,released_at=excluded.released_at,"
                "status=excluded.status",
                (
                    str(placement.get("placement_id", "")),
                    str(placement.get("node_id", "")),
                    str(placement.get("run_id", "")),
                    str(placement.get("trial_id", "")),
                    canonical_json(dict(placement.get("resources") or {})),
                    float(placement.get("reserved_at") or now()),
                    placement.get("released_at"),
                    str(placement.get("status", "RESERVED")),
                ),
            )
        return self.get_placement(str(placement.get("placement_id", "")))

    def get_placement(self, placement_id: str) -> dict[str, Any]:
        row = self._one(
            "SELECT * FROM node_placements WHERE placement_id=?", (placement_id,)
        )
        if row is None:
            raise NotFound(f"placement not found: {placement_id}")
        return self._placement_row(row)

    def list_placements(self, *, active_only: bool = False) -> list[dict[str, Any]]:
        sql = "SELECT * FROM node_placements"
        params: tuple[Any, ...] = ()
        if active_only:
            sql += " WHERE status='RESERVED'"
        sql += " ORDER BY reserved_at, placement_id"
        return [self._placement_row(row) for row in self._all(sql, params)]

    @staticmethod
    def _placement_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "placement_id": row["placement_id"],
            "node_id": row["node_id"],
            "run_id": row["run_id"],
            "trial_id": row["trial_id"],
            "resources": json.loads(row["resources_json"] or "{}"),
            "reserved_at": row["reserved_at"],
            "released_at": row["released_at"],
            "status": row["status"],
        }

    def list_active_leases(self, node_id: str | None = None) -> list[Lease]:
        sql = "SELECT * FROM leases WHERE status='ACTIVE'"
        params: list[Any] = []
        if node_id:
            sql += " AND node_id=?"
            params.append(node_id)
        sql += " ORDER BY acquired_at, lease_id"
        return [
            Lease(
                lease_id=row["lease_id"],
                trial_id=row["trial_id"],
                run_id=row["run_id"],
                node_id=row["node_id"],
                group_id=row["group_id"],
                holder_id=row["holder_id"],
                fence=row["fence"],
                attempt=row["attempt"],
                acquired_at=row["acquired_at"],
                heartbeat_at=row["heartbeat_at"],
                expires_at=row["expires_at"],
                status=LeaseStatus(row["status"]),
            )
            for row in self._all(sql, tuple(params))
        ]

    # -- projections ------------------------------------------------------

    def rebuild_projections(self, run_id: str) -> None:
        """Derive run status/summary from events + trial rows (idempotent)."""
        trials = self.list_trials(run_id)
        counts: dict[str, int] = {}
        for trial in trials:
            counts[trial.state.value] = counts.get(trial.state.value, 0) + 1
        terminal = all(t.state in {TrialState.VERDICT, TrialState.DEAD} for t in trials)
        run = self.get_run(run_id)
        if terminal and trials and run.status not in {
            RunStatus.CANCELLED,
            RunStatus.FAILED,
            RunStatus.COMPLETED,
        }:
            self.set_run_status(run_id, RunStatus.COMPLETED)
        self.set_run_summary(run_id, {"counts": counts, "trials": len(trials)})
