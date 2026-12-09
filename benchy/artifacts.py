"""Content-addressed artifact storage.

Artifacts are stored by SHA-256. Identical content is deduplicated. Every write
returns the hash that the event log, report, and evidence bundle cite.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from benchy.config import Settings
from benchy.domain import Artifact
from benchy.hashing import sha256_bytes
from benchy.store import Store


def trial_artifact_name(trial_id: str, attempt: int, leaf: str) -> str:
    """Run-scoped artifact name for evidence recorded by one trial *attempt*.

    A trial can execute more than once in a run: an infra failure retries it, a
    lost lease requeues it, a preemption restarts it. Every attempt records the
    same logical artifacts (transcript, verification, collected files) under the
    same trial id, and some of them legitimately differ byte-for-byte between
    attempts (the transcript grows, the verification payload changes). Naming
    both payloads alike puts two manifest entries with one name in the bundle
    and `benchy verify` can no longer say which bytes the name refers to.

    The attempt is therefore part of the name. Attempt 1 keeps the historical
    flat layout so single-attempt runs (the common case) keep their names;
    retries are namespaced under ``attempt-<n>/``. This mirrors the per-attempt
    checkpoint file that already embedded the attempt number.
    """
    number = max(1, int(attempt or 1))
    base = f"trial/{trial_id}"
    if number > 1:
        base = f"{base}/attempt-{number}"
    return f"{base}/{str(leaf).lstrip('/')}"


class ArtifactStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.blobs = settings.artifacts_dir / "blobs"
        self.tmp = settings.artifacts_dir / "tmp"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    def blob_path(self, sha256: str) -> Path:
        return self.blobs / sha256[:2] / sha256

    def put_bytes(
        self, data: bytes, name: str, media_type: str = "application/octet-stream"
    ) -> Artifact:
        digest = sha256_bytes(data)
        target = self.blob_path(digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            part = self.tmp / f"{digest}.part"
            part.write_bytes(data)
            os.replace(part, target)
        return Artifact(sha256=digest, name=name, size=len(data), media_type=media_type)

    def put_text(self, text: str, name: str, media_type: str = "text/plain") -> Artifact:
        return self.put_bytes(text.encode("utf-8"), name, media_type)

    def put_json(self, obj: Any, name: str) -> Artifact:
        from benchy.hashing import canonical_json

        return self.put_bytes(
            canonical_json(obj).encode("utf-8"), name, media_type="application/json"
        )

    def get_bytes(self, sha256: str) -> bytes:
        path = self.blob_path(sha256)
        if not path.exists():
            raise FileNotFoundError(f"artifact blob not found: {sha256}")
        return path.read_bytes()

    def get_text(self, sha256: str) -> str:
        return self.get_bytes(sha256).decode("utf-8", errors="replace")

    def has(self, sha256: str) -> bool:
        return self.blob_path(sha256).exists()

    def record(
        self, store: Store, run_id: str, artifact: Artifact, *, kind: str = "artifact"
    ) -> Artifact:
        store.record_artifact(run_id, artifact, kind=kind)
        return artifact

    def put_run_text(
        self, store: Store, run_id: str, text: str, name: str, *, kind: str = "artifact",
        media_type: str = "text/plain",
    ) -> Artifact:
        return self.put_run_bytes(
            store, run_id, text.encode("utf-8"), name, kind=kind, media_type=media_type
        )

    def put_run_bytes(
        self, store: Store, run_id: str, data: bytes, name: str, *, kind: str = "artifact",
        media_type: str = "application/octet-stream",
    ) -> Artifact:
        artifact = self.put_bytes(data, name, media_type)
        store.record_artifact(run_id, artifact, kind=kind)
        return artifact

    def put_run_json(
        self, store: Store, run_id: str, obj: Any, name: str, *, kind: str = "artifact"
    ) -> Artifact:
        artifact = self.put_json(obj, name)
        store.record_artifact(run_id, artifact, kind=kind)
        return artifact
