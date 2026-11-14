"""One id generator for every persisted entity.

Ids are prefixed, opaque, and stable. Deterministic ids are used where the
identity *is* the measurement (trials, runs) so that a retry or resume can
never create a duplicate unit of work.
"""

from __future__ import annotations

import hashlib
import re
import uuid

PREFIXES = frozenset(
    {
        "proj",
        "src",
        "harn",
        "bmk",
        "bmkv",
        "task",
        "mdl",
        "mep",
        "run",
        "trial",
        "att",
        "grp",
        "node",
        "lease",
        "ckpt",
        "act",
        "evt",
        "agent",
        "prop",
        "inc",
        "rec",
        "setup",
    }
)

_ID_RE = re.compile(r"^(?P<prefix>[a-z]+)_(?P<body>[A-Za-z0-9_-]{4,64})$")


def new_id(prefix: str) -> str:
    if prefix not in PREFIXES:
        raise ValueError(f"unknown id prefix: {prefix!r}")
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def deterministic_id(prefix: str, *parts: object, length: int = 16) -> str:
    """Stable id derived from measurement inputs (run, trial, checkpoint...)."""
    if prefix not in PREFIXES:
        raise ValueError(f"unknown id prefix: {prefix!r}")
    payload = "\x1f".join(str(part) for part in parts)
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return f"{prefix}_{digest[:length]}"


def valid_id(value: str, prefix: str | None = None) -> bool:
    match = _ID_RE.match(value or "")
    if not match:
        return False
    if prefix is not None and match.group("prefix") != prefix:
        return False
    return match.group("prefix") in PREFIXES
