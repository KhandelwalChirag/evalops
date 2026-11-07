"""Storage seam: Store / ArtifactStore interfaces with adapter-ready backends.

Local-first default: SQLite (WAL, ``BEGIN IMMEDIATE``, one writer) + a
content-addressed filesystem artifact store — exactly the behaviour of
:mod:`benchy.store` and :mod:`benchy.artifacts` today. This module does
not change the ``store.py`` schema; it defines the *protocols* a future
Postgres/S3 deployment must satisfy and the factory that selects a
backend from environment flags:

- ``BENCHY_DATABASE_URL`` — empty → SQLite. ``postgres://…`` → Postgres
  adapter (requires ``psycopg``; raises honestly without it).
- ``BENCHY_ARTIFACT_S3`` — empty → filesystem. ``s3://bucket/prefix`` →
  S3 adapter (requires ``boto3``; raises honestly without it).
- ``BENCHY_DATABASE_BACKEND`` / ``BENCHY_ARTIFACT_BACKEND`` — explicit
  override (``sqlite|postgres`` / ``fs|s3`` / ``auto``).

Queue claim semantics (documented, mirroring ``Store.claim_next_trial``):

- SQLite: one ``BEGIN IMMEDIATE`` transaction per claim — the single
  writer serializes claimants, so ``PENDING → PROVISIONING`` is atomic
  and a crash cannot claim work that was never committed.
- Postgres (future adapter): ``SELECT … FOR UPDATE SKIP LOCKED`` on the
  trial row plus the existing lease/fence invariant. ``SKIP LOCKED``
  means two workers never block on each other's row; the loser moves to
  the next queued trial. Lease fencing (``lease_fence``) is unchanged.

No cloud infrastructure is required to run the local tests; cloud adapters
are exercised only when their DSN/bucket env vars and drivers are present,
and are honestly skipped otherwise.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Mapping, Optional, Protocol

from benchy.config import Settings

# ---------------------------------------------------------------------------
# Protocols mirroring benchy/store.py + benchy/artifacts.py (subset)
# ---------------------------------------------------------------------------


class StoreProtocol(Protocol):
    """The event-store contract a deployment backend must satisfy."""

    def get_run(self, run_id: str) -> Any: ...
    def list_runs(self, *, project_id: str | None = None, status: str | None = None,
                  limit: int = 50, cursor: str | None = None) -> list[Any]: ...
    def get_trial(self, trial_id: str) -> Any: ...
    def list_trials(self, run_id: str, *, state: str | None = None,
                    model_id: str | None = None, task_id: str | None = None,
                    limit: int = 1000, offset: int = 0) -> list[Any]: ...
    def append_event(self, run_id: str, kind: str, data: Any, *, trial_id: str | None = None) -> Any: ...
    def list_events(self, run_id: str, *, after_seq: int = 0, limit: int = 500,
                    kind: str | None = None, trial_id: str | None = None) -> list[Any]: ...
    def claim_next_trial(self, *, holder_id: str, node_id: str, ttl_s: int = 60) -> Any: ...
    def close(self) -> None: ...


class ArtifactStoreProtocol(Protocol):
    """The content-addressed artifact contract (SHA-256 blobs, deduped)."""

    def put_bytes(self, data: bytes, name: str, media_type: str = ...) -> Any: ...
    def put_text(self, text: str, name: str, media_type: str = ...) -> Any: ...
    def get_bytes(self, sha256: str) -> bytes: ...
    def get_text(self, sha256: str) -> str: ...
    def has(self, sha256: str) -> bool: ...


POSTGRES_CLAIM_SQL = """
-- Postgres queue claim (future adapter): atomic, concurrent, non-blocking.
-- SKIP LOCKED lets concurrent workers claim different rows; the lease +
-- fence invariant is enforced by the same UPDATE as the state transition.
WITH next AS (
  SELECT t.trial_id
  FROM trials t
  JOIN runs r ON r.run_id = t.run_id
  WHERE t.state = 'PENDING' AND t.excluded = 0
    AND r.status IN ('QUEUED', 'RUNNING')
    AND NOT EXISTS (SELECT 1 FROM leases l WHERE l.trial_id = t.trial_id AND l.status = 'ACTIVE')
  ORDER BY t.created_at, t.trial_id
  FOR UPDATE OF t SKIP LOCKED
  LIMIT 1
)
UPDATE trials t
SET state = 'PROVISIONING', attempts = attempts + 1, lease_fence = lease_fence + 1
FROM next
WHERE t.trial_id = next.trial_id
RETURNING t.*;
"""

QUEUE_SEMANTICS = (
    "SQLite: BEGIN IMMEDIATE serializes claimants (one writer). "
    "Postgres: SELECT … FOR UPDATE SKIP LOCKED with lease fencing — "
    "concurrent workers claim disjoint rows and never block."
)


# ---------------------------------------------------------------------------
# Local adapters (thin wrappers — delegate, do not re-implement)
# ---------------------------------------------------------------------------


class SQLiteStoreAdapter:
    """StoreProtocol adapter over :class:`benchy.store.Store` (default)."""

    def __init__(self, settings: Settings | None = None, store: Any | None = None):
        if store is None:
            from benchy.store import Store

            store = Store(settings or Settings.load())
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)

    def close(self) -> None:
        self._store.close()


class LocalArtifactAdapter:
    """ArtifactStoreProtocol adapter over :class:`benchy.artifacts.ArtifactStore`."""

    def __init__(self, settings: Settings | None = None, store: Any | None = None):
        if store is None:
            from benchy.artifacts import ArtifactStore

            store = ArtifactStore(settings or Settings.load())
        self._store = store

    def __getattr__(self, name: str) -> Any:
        return getattr(self._store, name)


# ---------------------------------------------------------------------------
# Cloud adapters (honest stubs — driver/infra missing → explicit error)
# ---------------------------------------------------------------------------


class PostgresStore:
    """Postgres StoreProtocol stub (requires ``BENCHY_DATABASE_URL`` + psycopg).

    Schema mirrors the SQLite schema 1:1 (same tables; Postgres -specific
    types differ, claim uses :data:`POSTGRES_CLAIM_SQL`). Without a DSN or
    without the ``psycopg`` driver this raises :class:`RuntimeError`
    describing exactly what is missing — never a fake connection.
    """

    def __init__(self, dsn: str = "", *, pool_size: int = 5):
        dsn = (dsn or os.environ.get("BENCHY_DATABASE_URL", "")).strip()
        if not dsn:
            raise RuntimeError(
                "BENCHY_DATABASE_URL is not set; Postgres backend requires a DSN"
            )
        try:
            import psycopg  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "Postgres backend requires the 'psycopg' driver (pip install 'psycopg[binary]'); "
                "it is not installed in this environment"
            ) from exc
        # Connection is established lazily by the real adapter; this stub
        # intentionally does not open one here so imports stay side-effect free.
        self.dsn = dsn  # scrubbed in repr
        self._driver = "psycopg"

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return "PostgresStore(dsn=<redacted>)"


class S3ArtifactStore:
    """S3 ArtifactStoreProtocol stub (requires ``BENCHY_ARTIFACT_S3`` + boto3).

    Keys are ``{prefix}/blobs/{sha[0:2]}/{sha}`` mirroring the filesystem
    layout, so a bundle exported locally can be migrated by prefix copy.
    """

    def __init__(self, bucket: str = "", *, prefix: str = "benchy"):
        raw = (bucket or os.environ.get("BENCHY_ARTIFACT_S3", "")).strip()
        if not raw:
            raise RuntimeError(
                "BENCHY_ARTIFACT_S3 is not set; S3 backend requires a bucket (s3://bucket/prefix)"
            )
        if not raw.startswith("s3://"):
            raise RuntimeError(f"BENCHY_ARTIFACT_S3 must be an s3:// URI, got {raw!r}")
        try:
            import boto3  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "S3 backend requires the 'boto3' driver (pip install boto3); "
                "it is not installed in this environment"
            ) from exc
        self.bucket_uri = raw
        self._driver = "boto3"

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"S3ArtifactStore(bucket={self.bucket_uri!r})"


# ---------------------------------------------------------------------------
# Factory (env-flag driven, SQLite/FS default)
# ---------------------------------------------------------------------------


def backend_description(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Describe the selected backends without opening connections."""
    env = dict(os.environ if env is None else env)
    db_url = (env.get("BENCHY_DATABASE_URL") or "").strip()
    s3 = (env.get("BENCHY_ARTIFACT_S3") or "").strip()
    db_backend = (env.get("BENCHY_DATABASE_BACKEND") or "auto").strip().lower()
    art_backend = (env.get("BENCHY_ARTIFACT_BACKEND") or "auto").strip().lower()
    if db_backend == "auto":
        db_backend = "postgres" if db_url.startswith(("postgres://", "postgresql://")) else "sqlite"
    if art_backend == "auto":
        art_backend = "s3" if s3.startswith("s3://") else "fs"
    return {
        "database": db_backend,
        "database_url_set": "yes" if db_url else "no",
        "artifacts": art_backend,
        "artifact_s3_set": "yes" if s3 else "no",
    }


def get_store(settings: Settings | None = None, *, env: Mapping[str, str] | None = None) -> Any:
    """Return the configured store (SQLite by default).

    Postgres is returned only when ``BENCHY_DATABASE_URL`` names one *and*
    the driver imports; otherwise a :class:`RuntimeError` states what to
    install/configure. No connection is made by the stub constructors.
    """
    desc = backend_description(env)
    if desc["database"] == "postgres":
        dsn = ((env or os.environ).get("BENCHY_DATABASE_URL", "") if env is not None
               else os.environ.get("BENCHY_DATABASE_URL", ""))
        return PostgresStore(dsn)
    return SQLiteStoreAdapter(settings)


def get_artifact_store(settings: Settings | None = None, *, env: Mapping[str, str] | None = None) -> Any:
    """Return the configured artifact store (filesystem by default)."""
    desc = backend_description(env)
    if desc["artifacts"] == "s3":
        raw = ((env or os.environ).get("BENCHY_ARTIFACT_S3", "") if env is not None
               else os.environ.get("BENCHY_ARTIFACT_S3", ""))
        return S3ArtifactStore(raw)
    return LocalArtifactAdapter(settings)


__all__ = [
    "POSTGRES_CLAIM_SQL",
    "QUEUE_SEMANTICS",
    "ArtifactStoreProtocol",
    "LocalArtifactAdapter",
    "PostgresStore",
    "S3ArtifactStore",
    "SQLiteStoreAdapter",
    "StoreProtocol",
    "backend_description",
    "get_artifact_store",
    "get_store",
]
