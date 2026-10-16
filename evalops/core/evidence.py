"""Content-addressed evidence store + hash-chained run manifests + bundles.

The trust claim is only real if the evidence is first-class and immutable:

- Artifacts are stored by SHA-256; identical content is deduplicated.
- A RunManifest records every artifact plus the run config, and carries a
  digest over all of it (the chain).
- `export_bundle` writes a portable directory the customer can keep.
- `verify_bundle` recomputes everything and fails loudly on any mismatch.

(Design doc §3 D6, §5 retention decision.)
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from evalops.core.hashing import canonical_json, hash_json, sha256_bytes, sha256_file


@dataclass
class Artifact:
    name: str
    sha256: str
    size: int
    media_type: str = "application/octet-stream"

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "sha256": self.sha256,
            "size": self.size,
            "media_type": self.media_type,
        }


class ArtifactStore:
    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.blobs = self.root / "blobs"
        self.tmp = self.root / "tmp"
        self.blobs.mkdir(parents=True, exist_ok=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    def _blob_path(self, sha256: str) -> Path:
        return self.blobs / sha256[:2] / sha256

    def put_bytes(
        self, data: bytes, name: str, media_type: str = "application/octet-stream"
    ) -> Artifact:
        digest = sha256_bytes(data)
        target = self._blob_path(digest)
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            part = self.tmp / f"{digest}.part"
            part.write_bytes(data)
            os.replace(part, target)
        return Artifact(name=name, sha256=digest, size=len(data), media_type=media_type)

    def put_text(self, text: str, name: str, media_type: str = "text/plain") -> Artifact:
        return self.put_bytes(text.encode("utf-8"), name, media_type)

    def put_json(self, obj: Any, name: str) -> Artifact:
        data = canonical_json(obj).encode("utf-8")
        return self.put_bytes(data, name, media_type="application/json")

    def get_bytes(self, sha256: str) -> bytes:
        path = self._blob_path(sha256)
        if not path.exists():
            raise FileNotFoundError(f"artifact not found in store: {sha256}")
        return path.read_bytes()

    def has(self, sha256: str) -> bool:
        return self._blob_path(sha256).exists()


def _manifest_payload(
    run_id: str, config: dict[str, Any], created_at: float, extra: dict[str, Any],
    artifacts: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "run_id": run_id,
        "config": config,
        "created_at": created_at,
        "extra": extra,
        "artifacts": sorted(
            [{"name": a["name"], "sha256": a["sha256"], "size": a["size"], "media_type": a["media_type"]} for a in artifacts],
            key=lambda a: (a["name"], a["sha256"]),
        ),
    }


def compute_manifest_digest(
    run_id: str, config: dict[str, Any], created_at: float, extra: dict[str, Any],
    artifacts: list[dict[str, Any]],
) -> str:
    return hash_json(_manifest_payload(run_id, config, created_at, extra, artifacts))


@dataclass
class RunManifest:
    run_id: str
    config: dict[str, Any]
    created_at: float = field(default_factory=time.time)
    extra: dict[str, Any] = field(default_factory=dict)
    artifacts: list[Artifact] = field(default_factory=list)

    def add(self, artifact: Artifact) -> None:
        for existing in self.artifacts:
            if existing.name == artifact.name and existing.sha256 == artifact.sha256:
                return
        self.artifacts.append(artifact)

    def digest(self) -> str:
        return compute_manifest_digest(
            self.run_id, self.config, self.created_at, self.extra,
            [a.to_dict() for a in self.artifacts],
        )

    def to_dict(self) -> dict[str, Any]:
        payload = _manifest_payload(
            self.run_id, self.config, self.created_at, self.extra,
            [a.to_dict() for a in self.artifacts],
        )
        payload["digest"] = hash_json(payload)
        return payload

    def save(self, path: str | os.PathLike[str]) -> str:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return str(p)


def export_bundle(
    manifest: RunManifest,
    store: ArtifactStore,
    events_path: str | os.PathLike[str],
    bundle_dir: str | os.PathLike[str],
) -> str:
    """Write a portable, self-contained evidence bundle."""
    bundle = Path(bundle_dir)
    if bundle.exists():
        shutil.rmtree(bundle)
    (bundle / "artifacts").mkdir(parents=True, exist_ok=True)

    for artifact in manifest.artifacts:
        src = store._blob_path(artifact.sha256)
        if not src.exists():
            raise FileNotFoundError(f"cannot export missing artifact {artifact.sha256}")
        shutil.copyfile(src, bundle / "artifacts" / artifact.sha256)

    events_src = Path(events_path)
    if events_src.exists():
        shutil.copyfile(events_src, bundle / "events.jsonl")

    manifest.save(bundle / "manifest.json")
    return str(bundle)


def verify_bundle(bundle_dir: str | os.PathLike[str]) -> tuple[bool, list[str], Optional[dict[str, Any]]]:
    """Recompute all hashes. Returns (ok, errors, manifest_dict)."""
    bundle = Path(bundle_dir)
    errors: list[str] = []
    manifest_path = bundle / "manifest.json"
    if not manifest_path.exists():
        return False, [f"missing manifest: {manifest_path}"], None

    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, [f"manifest is not valid JSON: {exc}"], None

    stored_digest = manifest.get("digest")
    payload = {key: value for key, value in manifest.items() if key != "digest"}
    if stored_digest is None:
        errors.append("manifest has no digest field")
    else:
        recomputed = hash_json(payload)
        if recomputed != stored_digest:
            errors.append("manifest digest mismatch (manifest was modified)")

    artifacts = manifest.get("artifacts", [])
    if not artifacts:
        errors.append("manifest lists no artifacts")
    for artifact in artifacts:
        sha = artifact.get("sha256", "")
        path = bundle / "artifacts" / sha
        if not path.exists():
            errors.append(f"missing artifact blob: {sha[:12]}… ({artifact.get('name')})")
            continue
        actual = sha256_file(path)
        if actual != sha:
            errors.append(f"artifact hash mismatch: {artifact.get('name')} ({sha[:12]}…)")
        if artifact.get("size") != path.stat().st_size:
            errors.append(f"artifact size mismatch: {artifact.get('name')}")

    if not (bundle / "events.jsonl").exists():
        errors.append("missing events.jsonl")

    ok = not errors
    return ok, errors, manifest
