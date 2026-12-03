"""Canonical hashing and the shared clock.

Hashes are SHA-256 over canonical JSON (sorted keys, UTF-8, no NaN/Infinity).
This module is deliberately dependency-free: contracts and evidence must be
verifiable without the service.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from pathlib import Path
from typing import Any

from evalops.core.hashing import hash_tree, sha256_bytes, sha256_file, sha256_text  # re-export


def now() -> float:
    return time.time()


def now_at_least(previous: float) -> float:
    """Wall-clock time that never moves an audit stamp backwards.

    The host clock can step backwards (measured on WSL2 under load), so audit
    timestamps are floored per record: callers pass the stamp already stored
    on the record. This is deliberately not a process-wide clamp, so evidence,
    signing, lease and event timestamps keep reporting the real clock.
    """
    return max(now(), float(previous))


def _sanitize(value: Any) -> Any:
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ValueError("canonical JSON cannot encode NaN or Infinity")
        return value
    if isinstance(value, dict):
        return {str(k): _sanitize(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize(v) for v in value]
    return value


def canonical_json(value: Any) -> str:
    return json.dumps(
        _sanitize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
        default=str,
    )


def sha256_json(value: Any) -> str:
    return sha256_text(canonical_json(value))


def short_hash(value: Any) -> str:
    return sha256_json(value)[:16]


def read_text(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8", errors="replace")


def file_digest(path: str | Path) -> str:
    return sha256_file(path)


__all__ = [
    "canonical_json",
    "file_digest",
    "hash_tree",
    "now",
    "read_text",
    "sha256_bytes",
    "sha256_file",
    "sha256_json",
    "sha256_text",
    "short_hash",
]
