"""Build identity: `/health` names the code the server is actually running.

A stale checkout used to answer ``status: ok`` with nothing naming the code it
loaded, so the drift only surfaced as a mid-run ``INFRA_ENV`` exclusion
(2026-12-05). ``build`` must come from ``benchy.__file__`` (the package the
process imported), never from the CLI caller's cwd.

A checkout can answer from live git metadata. An installed wheel cannot: git is
gone once the package sits in ``site-packages``, so the build records the commit
it was built from and ships that record with the code (2026-12-10). The
"installed" tests below drive the same ``build_stamp.install_into`` call that
``setup.py``'s ``build_py`` makes, pointed at a real temporary git checkout, so
the install path is covered without a network build.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from benchy import build_info, build_stamp, doctor
from benchy.api import create_app
from benchy.config import Settings

BUILD_KEYS = {
    "commit",
    "dirty",
    "behind_origin_master",
    "checkout",
    "source",
    # The process, not just the checkout: two servers can import one commit,
    # and only these fields tell them apart (t_84f3c7ef).
    "version",
    "pid",
    "imported_at",
}
ROOT = Path(__file__).resolve().parents[2]

_GIT_ENV = {
    "GIT_AUTHOR_NAME": "benchy-test",
    "GIT_AUTHOR_EMAIL": "benchy-test@example.invalid",
    "GIT_COMMITTER_NAME": "benchy-test",
    "GIT_COMMITTER_EMAIL": "benchy-test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


@pytest.fixture(autouse=True)
def _clear_build_cache():
    """``build_identity`` is process-cached; each test starts from a clean cache."""
    build_info.build_identity.cache_clear()
    yield
    build_info.build_identity.cache_clear()


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        env={**os.environ, **_GIT_ENV},
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _repo_with_one_commit(root: Path) -> str:
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    (root / "a.txt").write_text("a\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-qm", "one")
    return _git(root, "rev-parse", "HEAD")


def _foreign_repo_with_package(base: Path) -> tuple[Path, str]:
    """A git-managed home that happens to contain ``site-packages``.

    This is the shape a dotfiles repo produces: the enclosing repository is real,
    but it is not the repository this package was written in.
    """
    foreign = base / "dotfiles"
    site_packages = foreign / "site-packages"
    (site_packages / "benchy").mkdir(parents=True)
    (foreign / "dotfiles.txt").write_text("x\n", encoding="utf-8")
    _git(foreign, "init", "-q", "-b", "master")
    _git(foreign, "add", "dotfiles.txt")
    _git(foreign, "commit", "-qm", "dotfiles")
    return site_packages, _git(foreign, "rev-parse", "HEAD")


def _copied_clean_checkout(tmp_path: Path, name: str) -> tuple[Path, str]:
    """``cp -a``-shaped copy: same content and mtimes, new inode and ctime."""
    original = tmp_path / f"{name}-original"
    sha = _repo_with_one_commit(original)
    copy = tmp_path / name
    shutil.copytree(original, copy, symlinks=True)
    return copy, sha


def _passing_doctor_probes() -> dict:
    return {
        "docker_probe": lambda: True,
        "port_probe": lambda host, port: True,
        "identity_probe": lambda host, port: False,
        "home_probe": lambda path: True,
        "model_probe": lambda settings: {
            "database": True,
            "external_endpoints": 1,
            "external_models": 1,
            "fixture_endpoints": 0,
            "key_references": 1,
            "env_keys": [],
        },
    }


def test_health_reports_build_commit_from_package_location_not_cwd(
    context, tmp_path, monkeypatch
):
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)

    # The caller's cwd is a different, non-git directory: the identity must
    # come from the package location, not from where the client runs.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", checkout)

    app = create_app(context.settings, context=context, start_worker=False)
    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    assert response.status_code == 200
    build = response.json()["build"]
    assert set(build) == BUILD_KEYS
    assert build["commit"] == sha
    assert build["checkout"] == checkout.name
    assert build["source"] == "git"


def test_doctor_warns_on_stale_checkout_behind_origin_master(tmp_path):
    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings,
        build_probe=lambda: {
            "commit": "a" * 40,
            "dirty": False,
            "behind_origin_master": 3,
            "checkout": "benchy-service",
            "source": "git",
        },
        **_passing_doctor_probes(),
    )

    stale = [c for c in payload["checks"].values() if c["name"] == "stale checkout"]
    assert len(stale) == 1
    check = stale[0]
    assert check["status"] == "warn"
    assert check["required"] is False
    assert "3 commit(s)" in check["detail"]
    assert "aaaaaaaaaaaa" in check["detail"]
    # A warning must not make doctor red.
    assert payload["ok"] is True


def test_build_identity_degrades_without_git(tmp_path, monkeypatch):
    """No git and no stamp: say so, and never claim the build is current.

    This is the shape a 2026-12-10 dogfood run hit — ``uv tool install`` from a
    clean checkout — except that install now carries a stamp and takes the
    ``stamped`` path below. What is left here is a package that genuinely
    cannot name its commit, and doctor must not call that a pass with a false
    reason ("not a git checkout" was wrong: the source was one).
    """
    plain = tmp_path / "wheel-install"
    plain.mkdir()
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", plain)

    identity = build_info.build_identity()  # must not raise

    assert identity["source"] == "unstamped"
    assert identity["commit"] is None
    assert identity["dirty"] is None
    assert identity["behind_origin_master"] is None
    assert identity["checkout"] == plain.name

    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings, build_probe=build_info.build_identity, **_passing_doctor_probes()
    )
    check = payload["checks"]["stale checkout"]
    assert check["status"] == "warn"
    assert check["required"] is False
    assert "no build stamp" in check["detail"]
    # An identity nobody has must not read as freshness.
    assert "current with" not in check["detail"]
    assert payload["ok"] is True


def test_installed_build_names_the_commit_it_was_built_from(tmp_path, monkeypatch):
    """The shipped install answers its own SHA from the build-time stamp.

    ``setup.py``'s ``build_py`` calls ``build_stamp.install_into`` with the
    wheel's build tree; this test makes the same call against a real clean git
    checkout and then asks ``build_info`` about the result. That is the exact
    pair of steps ``bash install.sh`` (uv tool → wheel → site-packages) takes,
    and the invariant it proves is the one that makes a bundle attributable.
    """
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)

    site_packages = tmp_path / "site-packages"
    package_dir = site_packages / "benchy"
    package_dir.mkdir(parents=True)
    written = build_stamp.install_into(site_packages, checkout)

    assert written["commit"] == sha
    assert written["dirty"] is False
    assert (package_dir / build_stamp.STAMP_FILE).exists()

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)
    identity = build_info.build_identity()

    assert identity["commit"] == sha
    assert identity["dirty"] is False
    assert identity["source"] == "stamped"
    # No checkout to compare against: the stamp carries no freshness claim.
    assert identity["behind_origin_master"] is None


def test_package_inside_a_foreign_repo_does_not_claim_its_head(
    context, tmp_path, monkeypatch
):
    """``git -C`` walks up: an enclosing repository is not this package's build.

    A git-managed home (a dotfiles repo, say) that happens to contain
    ``site-packages`` answers ``rev-parse HEAD`` with *its* commit. The build
    honestly recorded ``commit: null``; that answer must survive instead of
    being replaced by a confident, wrong SHA on the unauthenticated ``/health``.
    """
    site_packages, foreign_head = _foreign_repo_with_package(tmp_path)
    (site_packages / "benchy" / build_stamp.STAMP_FILE).write_text(
        json.dumps({"commit": None, "dirty": None, "version": "2.1.0"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)

    identity = build_info.build_identity()

    assert identity["source"] == "unstamped"
    assert identity["commit"] is None
    assert identity["checkout"] == "site-packages"
    # `benchy --version` must not print the enclosing repository's SHA either.
    assert build_info.short_identity() == "unstamped build"

    app = create_app(context.settings, context=context, start_worker=False)
    with TestClient(app) as client:
        build = client.get("/api/v1/health").json()["build"]

    assert set(build) == BUILD_KEYS
    assert build["commit"] is None
    assert build["source"] == "unstamped"
    assert build["commit"] != foreign_head


def test_stamped_package_inside_a_foreign_repo_names_its_own_build(
    tmp_path, monkeypatch
):
    """Live git from a *containing* repo must not outrank the build's own stamp."""
    site_packages, foreign_head = _foreign_repo_with_package(tmp_path)
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)
    build_stamp.install_into(site_packages, checkout)

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)
    identity = build_info.build_identity()

    assert identity["source"] == "stamped"
    assert identity["commit"] == sha
    assert identity["commit"] != foreign_head
    assert build_info.short_identity() == f"commit {sha[:12]}"


def test_install_from_a_modified_checkout_is_stamped_dirty(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)
    (checkout / "a.txt").write_text("changed\n", encoding="utf-8")

    site_packages = tmp_path / "site-packages"
    (site_packages / "benchy").mkdir(parents=True)
    written = build_stamp.install_into(site_packages, checkout)

    assert written["commit"] == sha
    assert written["dirty"] is True

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)
    assert build_info.build_identity()["dirty"] is True


def test_install_without_git_metadata_is_stamped_unstamped(tmp_path):
    plain = tmp_path / "not-a-checkout"
    plain.mkdir()
    (plain / "a.txt").write_text("a\n", encoding="utf-8")

    stamp = build_stamp.stamp_for(plain)

    assert stamp["commit"] is None
    assert stamp["dirty"] is None
    assert stamp["version"]


def _foreign_repo_with_source_tree(base: Path) -> tuple[Path, str]:
    """A git-managed home holding an unpacked sdist: a tree, not a checkout.

    The enclosing repository is real and committed, but the source tree inside
    it has no ``.git`` of its own — the shape a wheel built from an sdist
    unpacked into a home directory (or any repository) takes.
    """
    foreign = base / "git-managed-home"
    source = foreign / "unpacked-sdist"
    (source / "benchy").mkdir(parents=True)
    (source / "setup.py").write_text("# sdist\n", encoding="utf-8")
    (source / "benchy" / "__init__.py").write_text(
        '__version__ = "2.1.0"\n', encoding="utf-8"
    )
    (foreign / "notes.txt").write_text("x\n", encoding="utf-8")
    _git(foreign, "init", "-q", "-b", "master")
    _git(foreign, "add", "notes.txt", "unpacked-sdist")
    _git(foreign, "commit", "-qm", "unpacked")
    return source, _git(foreign, "rev-parse", "HEAD")


def test_a_source_tree_inside_a_foreign_repo_is_not_stamped_with_its_head(
    tmp_path,
):
    """``git -C`` walks up: an enclosing repository is not this tree's checkout.

    ``setup.py`` stamps ``ROOT`` — the tree being built. An sdist unpacked into a
    git-managed home is not a checkout, so asking git there answers with the
    *containing* repository's HEAD: a confident, wrong attribution that the
    stamp's own contract forbids (``commit`` is ``None`` when the source is not a
    git checkout) and that ``/health`` would report as ``stamped``
    (t_3b03bbd4, the build-time half of #206).
    """
    source, foreign_head = _foreign_repo_with_source_tree(tmp_path)
    # The defect is only reachable because git really does walk up here.
    assert _git(source, "rev-parse", "HEAD") == foreign_head

    stamp = build_stamp.stamp_for(source)

    assert stamp["commit"] is None
    assert stamp["dirty"] is None
    assert stamp["version"]
    assert foreign_head not in repr(stamp)


def test_a_real_checkout_root_still_stamps_its_own_head(tmp_path):
    """The only layout ``install.sh`` and release builds use keeps its stamp."""
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)

    stamp = build_stamp.stamp_for(checkout)
    assert stamp["commit"] == sha
    assert stamp["dirty"] is False

    (checkout / "a.txt").write_text("changed\n", encoding="utf-8")
    assert build_stamp.stamp_for(checkout)["commit"] == sha
    assert build_stamp.stamp_for(checkout)["dirty"] is True


def test_a_wheel_built_from_a_tree_inside_a_repo_reports_no_commit(
    tmp_path, monkeypatch
):
    """The build says "I do not know", so the install cannot inherit a wrong SHA.

    ``build_py`` writes the stamp from the source tree; a wheel built in a
    foreign repository used to ship that repository's commit and every surface
    that reads the stamp — ``/health`` and ``benchy --version`` — answered
    ``stamped`` with a commit that does not contain the running package.
    """
    source, foreign_head = _foreign_repo_with_source_tree(tmp_path)
    site_packages = tmp_path / "site-packages"
    (site_packages / "benchy").mkdir(parents=True)

    written = build_stamp.install_into(site_packages, source)
    assert written["commit"] is None
    assert written["dirty"] is None
    assert foreign_head not in repr(written)

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)
    identity = build_info.build_identity()
    assert identity["source"] == "unstamped"
    assert identity["commit"] is None
    # `executing_identity` is what `/health` answers with, and the version line
    # is what `benchy --version` prints: neither may name the foreign commit.
    executing = build_info.executing_identity()
    assert executing["commit"] is None
    assert executing["source"] == "unstamped"
    assert build_info.short_identity() == "unstamped build"


def test_a_copied_clean_checkout_is_not_dirty(tmp_path, monkeypatch):
    """``cp -a``/``rsync``/Docker ``COPY`` only invalidate the index stat cache.

    The index still describes the original inodes and ctimes, so ``diff-index``
    called every tracked file modified without comparing a single byte — and
    PR #186 now writes that verdict into the wheel (t_a7990b58). Each assertion
    gets its own fresh copy and runs before any refreshing git command, because
    the defect only shows on the *first* comparison.
    """
    copy, sha = _copied_clean_checkout(tmp_path, "identity-copy")
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", copy)
    identity = build_info.build_identity()
    assert identity["commit"] == sha
    assert identity["dirty"] is False

    stamp_copy, _ = _copied_clean_checkout(tmp_path, "stamp-copy")
    assert build_stamp.stamp_for(stamp_copy)["dirty"] is False

    # A refreshing command agrees with the fix: the copies are clean and only
    # the index was stale.
    assert _git(copy, "status", "--porcelain", "--untracked-files=no") == ""


def test_an_untracked_file_does_not_make_the_build_dirty(tmp_path):
    """"Dirty" means a tracked file differs from HEAD — stated, not implied.

    Untracked files are not part of the commit the stamp names, and this keeps
    the same default as ``git describe --dirty``: the stamp identifies a commit,
    it does not fingerprint the build directory.
    """
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)
    (checkout / "stray-script.sh").write_text("#!/bin/sh\n", encoding="utf-8")

    stamp = build_stamp.stamp_for(checkout)

    assert stamp["commit"] == sha
    assert stamp["dirty"] is False


def test_stamp_is_written_by_the_wheel_build_hook():
    """``pyproject.toml`` cannot express a build hook, so ``setup.py`` holds it.

    A text check is the only offline proof: setuptools is not installed in the
    test venv (the wheel build runs in an isolated environment), so the hook
    cannot be imported here.
    """
    hook = (ROOT / "setup.py").read_text(encoding="utf-8")
    assert "build_stamp.install_into" in hook
    assert "cmdclass" in hook
    assert "build_py" in hook


def test_doctor_names_a_stamped_build(tmp_path):
    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings,
        build_probe=lambda: {
            "commit": "c" * 40,
            "dirty": False,
            "behind_origin_master": None,
            "checkout": "site-packages",
            "source": "stamped",
        },
        **_passing_doctor_probes(),
    )

    check = payload["checks"]["stale checkout"]
    assert check["status"] == "pass"
    assert "cccccccccccc" in check["detail"]
    assert "stamped" in check["detail"]
    # Staleness cannot be judged without a checkout, and must not be implied.
    assert "current with" not in check["detail"]


def test_doctor_does_not_blame_git_when_a_checkout_has_no_origin_ref(
    tmp_path, monkeypatch
):
    checkout = tmp_path / "bench-only"
    sha = _repo_with_one_commit(checkout)
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", checkout)

    identity = build_info.build_identity()
    assert identity["source"] == "git"
    assert identity["behind_origin_master"] is None

    payload = doctor.run_doctor(
        Settings.load(tmp_path / "home"),
        build_probe=build_info.build_identity,
        **_passing_doctor_probes(),
    )
    check = payload["checks"]["stale checkout"]
    assert check["status"] == "pass"
    assert sha[:12] in check["detail"]
    assert "not checked" in check["detail"]
    assert "not a git checkout" not in check["detail"]


def test_health_status_stays_ok_when_behind(context):
    identity = {
        "commit": "b" * 40,
        "dirty": True,
        "behind_origin_master": 115,
        "checkout": "benchy-service",
        "source": "git",
    }
    app = create_app(
        context.settings,
        context=context,
        start_worker=False,
        build_identity=identity,
    )
    with TestClient(app) as client:
        response = client.get("/api/v1/health")

    # The watchdog restarts on a non-ok health: drift must never flip status.
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["build"]["behind_origin_master"] == 115


def test_build_identity_counts_a_local_origin_master_ref(tmp_path, monkeypatch):
    checkout = tmp_path / "stale-checkout"
    first = _repo_with_one_commit(checkout)
    _git(checkout, "update-ref", "refs/remotes/origin/master", first)
    (checkout / "b.txt").write_text("b\n", encoding="utf-8")
    _git(checkout, "add", "b.txt")
    _git(checkout, "commit", "-qm", "two")
    _git(checkout, "update-ref", "refs/remotes/origin/master", "HEAD")
    _git(checkout, "checkout", "-q", "--detach", first)
    # Dirty the tracked tree without touching the local origin ref.
    (checkout / "a.txt").write_text("changed\n", encoding="utf-8")

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", checkout)
    identity = build_info.build_identity()

    # The package root *is* the repository here, so live git stays authoritative:
    # refusing an enclosing repo must not turn a real checkout unstamped.
    assert Path(_git(checkout, "rev-parse", "--show-toplevel")).resolve() == (
        checkout.resolve()
    )
    assert identity["commit"] == first
    assert identity["behind_origin_master"] == 1
    assert identity["dirty"] is True
    assert identity["source"] == "git"


def test_version_line_names_the_stamp_of_an_installed_build(tmp_path, monkeypatch):
    checkout = tmp_path / "checkout-fixture"
    sha = _repo_with_one_commit(checkout)
    site_packages = tmp_path / "site-packages"
    (site_packages / "benchy").mkdir(parents=True)
    build_stamp.install_into(site_packages, checkout)

    monkeypatch.setattr(build_info, "PACKAGE_ROOT", site_packages)

    # `benchy --version` is the first thing a user runs; it must not be the one
    # surface that answers "2.1.0" to "which code am I running".
    assert build_info.short_identity() == f"commit {sha[:12]}"


def test_version_line_says_unstamped_when_it_cannot_know(tmp_path, monkeypatch):
    plain = tmp_path / "wheel-install"
    plain.mkdir()
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", plain)

    assert build_info.short_identity() == "unstamped build"


def test_executing_identity_names_the_process_not_only_the_checkout(
    tmp_path, monkeypatch
):
    checkout = tmp_path / "checkout-fixture"
    _repo_with_one_commit(checkout)
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", checkout)

    identity = build_info.executing_identity()

    assert identity["commit"] == build_info.build_identity()["commit"]
    assert identity["pid"] == os.getpid()
    assert isinstance(identity["imported_at"], float)
    assert identity["version"]


def test_same_build_refuses_a_dirty_tree_and_accepts_one_process():
    dirty = {"commit": "a" * 40, "dirty": True, "pid": 1, "imported_at": 1.0}
    clean = {"commit": "a" * 40, "dirty": False, "pid": 2, "imported_at": 2.0}
    other = {"commit": "b" * 40, "dirty": False, "pid": 3, "imported_at": 3.0}

    assert build_info.same_build(clean, {"commit": "a" * 40, "dirty": False}) is True
    assert build_info.same_build(clean, other) is False
    # A dirty tree is never provably the same code, even at the same commit.
    assert build_info.same_build(dirty, clean) is False
    # ...but the same process is trivially itself, dirty or not.
    assert build_info.same_build(dirty, dict(dirty)) is True
    # Unprovable is not "same".
    assert build_info.same_build(None, clean) is None
    assert build_info.same_build({}, {}) is None


def test_same_build_falls_back_to_the_version_when_git_is_unavailable():
    left = {"commit": None, "version": "0.4.0", "dirty": None, "source": "unknown"}
    right = {"commit": None, "version": "0.4.0", "dirty": None, "source": "unknown"}

    assert build_info.same_build(left, right) is True
    assert build_info.same_build(left, {**right, "version": "0.3.9"}) is False
    # A git side that names a commit is not comparable with a side that cannot.
    assert build_info.same_build(left, {**right, "source": "git", "commit": "a" * 40}) is None


def test_same_build_treats_an_unstamped_build_as_not_git():
    """The build stamp renamed the non-git source; the comparison must follow.

    ``_unknown()`` reported ``source: "unknown"``; ``_unstamped()`` reports
    ``"unstamped"``. Identities outlive the rename (bundles and run records kept
    on disk), so a wheel install must still compare by version instead of
    degrading to "unprovable". Master's test above spells "unknown" literally,
    so it cannot catch this on its own.
    """
    left = {"commit": None, "version": "2.1.0", "dirty": None, "source": "unstamped"}
    right = dict(left)

    assert build_info.same_build(left, right) is True
    assert build_info.same_build(left, {**right, "version": "2.0.9"}) is False
    # An identity recorded before the rename still means the same thing.
    assert build_info.same_build(left, {**right, "source": "unknown"}) is True
    # The real shape of an un-stamped install round-trips through the module.
    assert build_info.same_build(
        {**left, "source": build_info.SOURCE_UNSTAMPED}, right
    ) is True
