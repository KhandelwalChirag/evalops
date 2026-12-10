"""Build-time record of the commit a wheel was built from.

``build_info`` asks git which commit it is running from, and a checkout answers
truthfully. An installed copy cannot: ``uv tool install`` / ``pipx`` / ``pip``
copy the package into ``site-packages``, so by the time a user runs the server
there is no repository left to ask and every field degraded to ``null``
(2026-12-10 dogfood run: a clean checkout at ``9723f81`` installed through
``install.sh`` reported ``commit: null`` / ``source: unknown``).

The information exists only at build time, so the build records it and ships the
record next to the code it describes. ``setup.py``'s ``build_py`` command calls
:func:`install_into` with the wheel's build tree — never the source tree, so a
checkout keeps deriving identity live from git instead of reading a stale file.

The stamp deliberately holds no timestamp: a reproducible wheel must be a
function of its source, and a build clock would make two builds of one commit
differ.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

STAMP_FILE = "_build_stamp.json"
PACKAGE_DIR_NAME = "benchy"

_SHA_LEN = 40
_GIT_TIMEOUT_S = 5


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            timeout=_GIT_TIMEOUT_S,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_stdout(root: Path, *args: str) -> str | None:
    result = _git(root, *args)
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip()


def stamp_for(root: Path) -> dict[str, Any]:
    """Return what this checkout can say about itself; never raises.

    ``commit`` is ``None`` when the source is not a git checkout (an exported
    tree, an sdist unpacked without history) — the build then ships an explicit
    "I do not know" instead of inventing one, and ``build_info`` labels it
    ``unstamped``.
    """
    commit = _git_stdout(root, "rev-parse", "HEAD")
    if not commit or len(commit) != _SHA_LEN:
        commit = None

    dirty: bool | None = None
    if commit is not None:
        # ``diff-index --quiet`` is O(tree metadata); exit 1 means "modified".
        result = _git(root, "diff-index", "--quiet", "HEAD", "--")
        if result is not None and result.returncode in (0, 1):
            dirty = result.returncode == 1

    from benchy import __version__  # imported here: no import cycle at build time

    return {"commit": commit, "dirty": dirty, "version": __version__}


def render(stamp: dict[str, Any]) -> str:
    """Serialise a stamp deterministically (sorted keys, trailing newline)."""
    return json.dumps(stamp, sort_keys=True, indent=2) + "\n"


def install_into(build_lib: Path, source_root: Path) -> dict[str, Any]:
    """Write the stamp into a wheel build tree and return what was written.

    ``build_lib`` is setuptools' ``self.build_lib``: the directory that becomes
    the wheel. The package directory is created if the caller writes the stamp
    before ``build_py`` copies the package (``setup.py`` writes it after, so it
    normally exists already).
    """
    stamp = stamp_for(source_root)
    package_dir = Path(build_lib) / PACKAGE_DIR_NAME
    package_dir.mkdir(parents=True, exist_ok=True)
    (package_dir / STAMP_FILE).write_text(render(stamp), encoding="utf-8")
    return stamp
