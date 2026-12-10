"""Identity of the code the running process was imported from.

``/health`` is the only unauthenticated surface that can tell an operator which
code a server is executing. It used to answer ``status: ok`` while the process
ran a checkout 115 commits behind ``origin/master``; the drift then surfaced as
a mid-run ``INFRA_ENV`` exclusion instead of a named warning.

Everything is derived from ``benchy.__file__``: the server answering ``/health``
is a separate process from the CLI caller, so the caller's cwd says nothing
about the code the server loaded. The value is computed once per process and
cached; no request shells out and nothing here touches the network.

Three sources answer, in this order:

``git``
    The package sits inside a checkout, so live git metadata is authoritative —
    including how far behind the local ``origin/master`` ref it is.

``stamped``
    The package sits in ``site-packages`` (``install.sh`` → ``uv tool``/``pipx``/
    ``pip``) and carries the commit its build recorded
    (:mod:`benchy.build_stamp`). There is no checkout to compare against, so
    ``behind_origin_master`` is ``null`` and the value claims attribution only,
    never freshness.

``unstamped``
    Neither applies. The build cannot name the commit it runs, and that is said
    instead of ``unknown`` (2026-12-10: a clean checkout at ``9723f81`` installed
    through ``install.sh`` reported ``source: "unknown"``, and doctor called it a
    pass with the false reason "not a git checkout").
"""

from __future__ import annotations

import functools
import json
import subprocess
from pathlib import Path
from typing import Any

import benchy

from benchy.build_stamp import PACKAGE_DIR_NAME, STAMP_FILE

PACKAGE_ROOT = Path(benchy.__file__).resolve().parent.parent

_GIT_TIMEOUT_S = 2
_SHA_LEN = 40

SOURCE_GIT = "git"
SOURCE_STAMPED = "stamped"
SOURCE_UNSTAMPED = "unstamped"


def _stamp_path() -> Path:
    """Where the build stamp lives, resolved per call (tests move the root)."""
    return PACKAGE_ROOT / PACKAGE_DIR_NAME / STAMP_FILE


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


def _unstamped() -> dict[str, Any]:
    return {
        "commit": None,
        "dirty": None,
        "behind_origin_master": None,
        "checkout": PACKAGE_ROOT.name or None,
        "source": SOURCE_UNSTAMPED,
    }


def _git_identity() -> dict[str, Any] | None:
    """Live identity of a checkout, or ``None`` when this is not one."""
    commit = _git_stdout("rev-parse", "HEAD")
    if not commit or len(commit) != _SHA_LEN:
        return None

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
        "checkout": PACKAGE_ROOT.name or None,
        "source": SOURCE_GIT,
    }


def _stamp_identity() -> dict[str, Any] | None:
    """The commit this installed build was built from, or ``None``.

    A stamp without a commit is not an identity: the build had no git metadata,
    and reporting it as one is the false attribution this module exists to
    prevent.
    """
    try:
        raw = _stamp_path().read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        stamp = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(stamp, dict):
        return None

    commit = stamp.get("commit")
    if not isinstance(commit, str) or len(commit) != _SHA_LEN:
        return None
    dirty = stamp.get("dirty")
    return {
        "commit": commit,
        "dirty": dirty if isinstance(dirty, bool) else None,
        # The stamp says which commit; it cannot know what origin/master is now.
        "behind_origin_master": None,
        "checkout": PACKAGE_ROOT.name or None,
        "source": SOURCE_STAMPED,
    }


def _derive() -> dict[str, Any]:
    return _git_identity() or _stamp_identity() or _unstamped()


@functools.lru_cache(maxsize=1)
def build_identity() -> dict[str, Any]:
    """Return the cached build identity of this process' package.

    Degrades to ``source: "unstamped"`` (never raises) for a package that is
    neither a checkout nor a stamped build, a missing git binary, or a hung
    filesystem.
    """
    return _derive()


def short_identity() -> str:
    """One-line attribution for ``benchy --version`` and startup banners."""
    identity = build_identity()
    commit = (identity.get("commit") or "")[:12]
    if not commit:
        return "unstamped build"
    return f"commit {commit}" + (", dirty" if identity.get("dirty") else "")
