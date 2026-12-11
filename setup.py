"""Packaging hook that ``pyproject.toml`` cannot express.

``pyproject.toml`` carries all the metadata; the only thing it cannot describe
is a build step, and there is exactly one: embed the commit the wheel was built
from so an installed Benchy can name the code it is running
(:mod:`benchy.build_stamp`, 2026-12-10 dogfood finding).

The stamp is written into ``self.build_lib`` — the directory that becomes the
wheel — so the source tree is never modified. A checkout run keeps using live
git metadata; only an installed copy reads the stamp.
"""

from __future__ import annotations

import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py as _build_py

ROOT = Path(__file__).resolve().parent
# The build environment has no installed `benchy`; import the one being built.
sys.path.insert(0, str(ROOT))


class build_py(_build_py):
    """``build_py`` plus the build stamp, written after the package is copied."""

    def run(self) -> None:
        super().run()
        from benchy import build_stamp

        written = build_stamp.install_into(Path(self.build_lib), ROOT)
        commit = written["commit"] or "unstamped (source has no git metadata)"
        self.announce(f"benchy build stamp: {commit}", level=2)


setup(cmdclass={"build_py": build_py})
