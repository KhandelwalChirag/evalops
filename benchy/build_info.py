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
    The package root *is* a checkout's top level, so live git metadata is
    authoritative — including how far behind the local ``origin/master`` ref it
    is. Merely sitting inside some enclosing repository (a git-managed home, a
    dotfiles repo) is not a checkout of this package: git walks up, so that
    answer would name a commit that does not contain the running code.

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
import os
import subprocess
import time
from pathlib import Path
from typing import Any

import benchy

from benchy.build_stamp import PACKAGE_DIR_NAME, STAMP_FILE, working_tree_dirty

PACKAGE_ROOT = Path(benchy.__file__).resolve().parent.parent

_GIT_TIMEOUT_S = 2
_SHA_LEN = 40

SOURCE_GIT = "git"
SOURCE_STAMPED = "stamped"
SOURCE_UNSTAMPED = "unstamped"


def _stamp_path() -> Path:
    """Where the build stamp lives, resolved per call (tests move the root)."""
    return PACKAGE_ROOT / PACKAGE_DIR_NAME / STAMP_FILE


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
    # ``git -C`` walks up: a package root that merely sits *inside* some
    # repository (a git-managed home, a dotfiles repo) would otherwise be
    # answered with that repository's HEAD. Only the package root itself being
    # the repository makes git the authority.
    toplevel = _git_stdout("rev-parse", "--show-toplevel")
    if not toplevel or Path(toplevel).resolve() != PACKAGE_ROOT.resolve():
        return None

    commit = _git_stdout("rev-parse", "HEAD")
    if not commit or len(commit) != _SHA_LEN:
        return None

    # One definition of "dirty" for both the live answer and the build stamp:
    # ``working_tree_dirty`` refreshes the index before comparing.
    dirty = working_tree_dirty(PACKAGE_ROOT)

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
    # "Not a git checkout" has had two names: ``_unknown()`` said "unknown" and
    # this branch's ``_unstamped()`` says "unstamped". Identities survive on
    # disk (bundles, run records), so a comparison must treat both as the same
    # claim -- otherwise two identical wheel installs read as unprovable and the
    # version fallback below is dead code in production while its test, which
    # spells "unknown" literally, stays green.
    _non_git = (SOURCE_UNSTAMPED, "unknown")
    non_git = left.get("source") in _non_git and right.get("source") in _non_git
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
