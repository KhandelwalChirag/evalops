"""Release artifact: the shipped wheel names the commit it was built from.

``uv build`` with no flags builds the sdist first and then the wheel *from that
sdist*: ``build_py`` runs in an unpacked copy with no ``.git``, so the stamp is
``{"commit": null}`` and an install produced by
``scripts/release/build_release.sh`` cannot name its own SHA (t_54df7455, one
artifact hop after t_de977a4d).

This test drives the release script itself on a throwaway git checkout and reads
the wheel member an installed ``/health`` answers from, so it fails both when
the stamp hook is dropped from ``setup.py`` and when the wheel is built through
the sdist round-trip. The sdist stays stamp-free: it is source, not an install.

Slow by design — two real builds. Skipped only when ``uv`` is not on PATH.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    shutil.which("uv") is None, reason="uv is required to build a release wheel"
)

ROOT = Path(__file__).resolve().parents[2]
_TREES = ("benchy", "evalops", "scripts/release")
_FILES = ("pyproject.toml", "uv.lock", "setup.py", "README.md", "LICENSE", "CHANGELOG.md")
_COPY_IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc")

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "benchy-test",
    "GIT_AUTHOR_EMAIL": "benchy-test@example.invalid",
    "GIT_COMMITTER_NAME": "benchy-test",
    "GIT_COMMITTER_EMAIL": "benchy-test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _release_checkout(dest: Path) -> str:
    """Copy the build inputs into ``dest`` and commit them; return the SHA."""
    dest.mkdir()
    for name in _FILES:
        shutil.copyfile(ROOT / name, dest / name)
    for name in _TREES:
        shutil.copytree(ROOT / name, dest / name, ignore=_COPY_IGNORE)

    env = {**os.environ, **_GIT_ENV}

    def git(*args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(dest), *args], capture_output=True, text=True, env=env
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    git("init", "-q", "-b", "master")
    git("add", "-A")
    git("commit", "-qm", "release fixture")
    return git("rev-parse", "HEAD")


def test_release_script_ships_a_wheel_stamped_with_the_build_commit(tmp_path):
    checkout = tmp_path / "release-checkout"
    sha = _release_checkout(checkout)

    result = subprocess.run(
        ["bash", "scripts/release/build_release.sh", "--skip-install-check"],
        cwd=checkout,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHON": sys.executable},
    )
    assert result.returncode == 0, f"{result.stdout}\n{result.stderr}"

    version = tomllib.loads(
        (checkout / "pyproject.toml").read_text(encoding="utf-8")
    )["project"]["version"]
    dist = checkout / "dist"
    wheel = dist / f"evalops-{version}-py3-none-any.whl"
    assert wheel.exists(), sorted(path.name for path in dist.iterdir())

    with zipfile.ZipFile(wheel) as archive:
        stamp = json.loads(archive.read("benchy/_build_stamp.json").decode("utf-8"))

    assert stamp["commit"] == sha
    assert stamp["dirty"] is False
    assert stamp["version"] == version

    # The sdist is source, not an install: it carries no build record that would
    # be stale the moment it is unpacked.
    with tarfile.open(dist / f"evalops-{version}.tar.gz") as archive:
        members = archive.getnames()
    assert not any(name.endswith("_build_stamp.json") for name in members)
    assert any(name.endswith("/setup.py") for name in members)
