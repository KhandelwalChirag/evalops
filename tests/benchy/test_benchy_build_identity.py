"""Build identity: `/health` names the code the server is actually running.

A stale checkout used to answer ``status: ok`` with nothing naming the code it
loaded, so the drift only surfaced as a mid-run ``INFRA_ENV`` exclusion
(2026-12-05). ``build`` must come from ``benchy.__file__`` (the package the
process imported), never from the CLI caller's cwd.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from benchy import build_info, doctor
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
    plain = tmp_path / "wheel-install"
    plain.mkdir()
    monkeypatch.setattr(build_info, "PACKAGE_ROOT", plain)

    identity = build_info.build_identity()  # must not raise

    assert identity["source"] == "unknown"
    assert identity["commit"] is None
    assert identity["dirty"] is None
    assert identity["behind_origin_master"] is None
    assert identity["checkout"] == plain.name

    settings = Settings.load(tmp_path / "home")
    payload = doctor.run_doctor(
        settings, build_probe=build_info.build_identity, **_passing_doctor_probes()
    )
    check = payload["checks"]["stale checkout"]
    assert check["status"] == "pass"
    assert check["required"] is False
    assert "unavailable" in check["detail"]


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

    assert identity["commit"] == first
    assert identity["behind_origin_master"] == 1
    assert identity["dirty"] is True
    assert identity["source"] == "git"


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
