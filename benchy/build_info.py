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
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import benchy

PACKAGE_ROOT = Path(benchy.__file__).resolve().parent.parent

_GIT_TIMEOUT_S = 2
_SHA_LEN = 40

# The process that imported this module. ``build_identity`` names a *checkout*;
# a measurement needs the *process* that executed it, which is what these add:
# two servers can import the same commit, but only one of them ran the trial.
_IMPORTED_AT = time.time()
_PID = os.getpid()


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


def executing_identity() -> dict[str, Any]:
    """The checkout identity plus the process that is executing right now.

    A bundle records *this*, not ``build_identity``: the sealed report must name
    the code that executed the trials and finalised the run. ``pid`` and
    ``imported_at`` make two processes running the same commit distinguishable,
    which is what turns "some worker finalized this run" into a fact.

    Not cached itself — ``build_identity`` already caches the expensive part,
    and tests replace ``PACKAGE_ROOT`` between cases.
    """
    return {
        **build_identity(),
        "version": str(getattr(benchy, "__version__", "") or ""),
        "pid": _PID,
        "imported_at": _IMPORTED_AT,
    }


def same_build(left: dict[str, Any] | None, right: dict[str, Any] | None) -> bool | None:
    """True/False whether two identities are the same executable code.

    ``None`` means it cannot be proved either way (one side reports no build at
    all). A dirty tree is never "the same build" as anything: its commit does
    not describe the code it is running, so no hash or commit identifies it.
    """
    if not isinstance(left, dict) or not isinstance(right, dict):
        return None
    # The same process is trivially the same build, even from a dirty tree: the
    # identity was computed once at import, so nothing can have drifted.
    if (
        left.get("pid") is not None
        and left.get("pid") == right.get("pid")
        and left.get("imported_at") == right.get("imported_at")
    ):
        return True
    if left.get("dirty") is True or right.get("dirty") is True:
        return False
    left_commit = str(left.get("commit") or "")
    right_commit = str(right.get("commit") or "")
    if left_commit and right_commit:
        return left_commit == right_commit
    # Only two non-git installs may be compared by version: a checkout that
    # reports no commit while the other side names one cannot be shown to be the
    # same code, and "same version number" is not evidence when both are git.
    left_version = str(left.get("version") or "")
    right_version = str(right.get("version") or "")
    non_git = left.get("source") == "unknown" and right.get("source") == "unknown"
    if non_git and left_version and right_version:
        return left_version == right_version
    return None


def describe(identity: dict[str, Any] | None) -> str:
    """One line an operator can act on: checkout@commit (pid, version)."""
    if not isinstance(identity, dict):
        return "unknown build"
    checkout = identity.get("checkout") or "unknown-checkout"
    commit = str(identity.get("commit") or "")[:12] or "no-commit"
    dirty = " (dirty tree)" if identity.get("dirty") is True else ""
    pid = identity.get("pid")
    version = identity.get("version") or "unknown-version"
    where = f", pid {pid}" if pid is not None else ""
    return f"{checkout}@{commit}{dirty} (benchy {version}{where})"
