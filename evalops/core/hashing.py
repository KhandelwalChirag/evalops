"""Canonical hashing utilities.

Two kinds of hashes matter in this system:

- **Content hashes** (bytes, files, JSON blobs) — used by the evidence store.
- **Tree hashes** — a canonical fingerprint of a workspace's *file tree*
  (relative paths + content hashes, sorted). Used to answer "are these two
  environments the same?" without depending on image IDs or mtimes, which
  are volatile and would never match (design doc §7, S2).

All hashes are SHA-256, hex-encoded.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, Iterable

DEFAULT_EXCLUDES = frozenset(
    {
        ".git",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        ".venv",
        "venv",
        ".tox",
        ".evalops",
    }
)

_CHUNK = 1024 * 1024


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return sha256_bytes(text.encode("utf-8"))


def sha256_file(path: str | os.PathLike[str]) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(_CHUNK)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def canonical_json(obj: Any) -> str:
    """Deterministic JSON: sorted keys, compact separators, ASCII-safe."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, default=str)


def hash_json(obj: Any) -> str:
    return sha256_text(canonical_json(obj))


def hash_tree(root: str | os.PathLike[str], excludes: Iterable[str] = DEFAULT_EXCLUDES) -> str:
    """Canonical fingerprint of a directory tree.

    Sorted relative paths + content hashes; volatile metadata (mtime, perms,
    inode) is deliberately excluded so that two identical checkouts hash equal.
    """
    root_path = Path(root)
    if not root_path.exists():
        raise FileNotFoundError(f"tree root does not exist: {root_path}")
    excludes = frozenset(excludes)
    entries: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if d not in excludes)
        for name in sorted(filenames):
            file_path = Path(dirpath) / name
            try:
                rel = file_path.relative_to(root_path).as_posix()
                digest = sha256_file(file_path)
            except OSError:
                # Unreadable file (broken symlink, permission) — record the
                # fact rather than crash, so the hash stays computable.
                rel = file_path.relative_to(root_path).as_posix()
                digest = "unreadable"
            entries.append(f"{rel}\0{digest}")
    return sha256_text("\n".join(entries))


def hash_fs_map(fs: dict[str, str]) -> str:
    """Tree-hash equivalent for an in-memory path->content mapping (fake sandbox)."""
    entries = [f"{path}\0{sha256_text(content)}" for path, content in sorted(fs.items())]
    return sha256_text("\n".join(entries))
