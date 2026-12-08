"""Identity of the checkout the running process was imported from.

``/health`` is the only unauthenticated surface that can tell an operator which
code a server is executing. It used to answer ``status: ok`` while the process
ran a checkout 115 commits behind ``origin/master``; the drift then surfaced as
a mid-run ``INFRA_ENV`` exclusion instead of a named warning.

Everything is derived from ``benchy.__file__``: the server answering ``/health``
is a separate process from the CLI caller, so the caller's cwd says nothing
about the code the server loaded. The value is computed once per process and
cached; no request shells out and nothing here touches the network.
"""

from __future__ import annotations

import functools
import subprocess
from pathlib import Path
from typing import Any

import benchy

PACKAGE_ROOT = Path(benchy.__file__).resolve().parent.parent

_GIT_TIMEOUT_S = 2
_SHA_LEN = 40


def _git(*args: str) -> subprocess.CompletedProcess[str] | None:
    """Run one git command in the package checkout; ``None`` if git is unusable."""
    try:
        return subprocess.run(
            ["git", "-C", str(PACKAGE_ROOT), *args],
            timeout=_GIT_TIMEOUT_S,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_stdout(*args: str) -> str | None:
    result = _git(*args)
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip()


def _unknown(checkout: str | None) -> dict[str, Any]:
    return {
        "commit": None,
        "dirty": None,
        "behind_origin_master": None,
        "checkout": checkout,
        "source": "unknown",
    }


def _derive() -> dict[str, Any]:
    checkout = PACKAGE_ROOT.name or None
    commit = _git_stdout("rev-parse", "HEAD")
    if not commit or len(commit) != _SHA_LEN:
        return _unknown(checkout)

    # ``diff-index --quiet`` is O(tree metadata), not the whole-tree stat that
    # ``git status --porcelain`` performs; exit 1 means "dirty".
    dirty_result = _git("diff-index", "--quiet", "HEAD", "--")
    dirty = (
        None
        if dirty_result is None or dirty_result.returncode not in (0, 1)
        else dirty_result.returncode == 1
    )

    # Local ref only: never fetch in a request path.
    behind_raw = _git_stdout("rev-list", "--count", "HEAD..origin/master")
    behind = int(behind_raw) if behind_raw and behind_raw.isdigit() else None

    return {
        "commit": commit,
        "dirty": dirty,
        "behind_origin_master": behind,
        "checkout": checkout,
        "source": "git",
    }


@functools.lru_cache(maxsize=1)
def build_identity() -> dict[str, Any]:
    """Return the cached build identity of this process' checkout.

    Degrades to ``source: "unknown"`` (never raises) for a wheel install, a
    missing git binary, a non-git tree, or a hung filesystem.
    """
    return _derive()
