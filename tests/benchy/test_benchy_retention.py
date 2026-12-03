"""Retention, cleanup, and disk-safety contract.

All Docker interaction is injected: these tests never touch the real daemon or
any existing image/container on the host.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchy.demo import wait_for_run
from benchy.errors import NotFound, ValidationError
from benchy.retention import (
    DiskStatus,
    DockerInventory,
    RetentionOptions,
    RetentionService,
    check_disk,
    clean,
    container_is_owned,
    disk_preflight,
    human_duration,
    image_is_owned,
    parse_duration,
    summarize,
)


class FakeDocker:
    """Deterministic stand-in for DockerInventory."""

    def __init__(self, *, containers=None, images=None, in_use=()):
        self._containers = [dict(item) for item in (containers or [])]
        self._images = [dict(item) for item in (images or [])]
        self._in_use = set(in_use)
        self.removed_containers: list[str] = []
        self.removed_images: list[str] = []

    def containers(self):
        return [dict(item) for item in self._containers]

    def images(self):
        return [dict(item) for item in self._images]

    def image_in_use(self, image_id: str) -> bool:
        return image_id in self._in_use

    def remove_container(self, container_id: str) -> bool:
        self.removed_containers.append(container_id)
        return any(item.get("id") == container_id for item in self._containers)

    def remove_image(self, image_id: str) -> bool:
        self.removed_images.append(image_id)
        return any(item.get("id") == image_id for item in self._images)


def _container(ident: str, name: str, state: str, *, managed: bool, created: float = 1.0):
    labels = {"benchy.managed": "true"} if managed else {}
    return {
        "id": ident,
        "name": name,
        "state": state,
        "labels": labels,
        "created_at": created,
    }


def _image(ident: str, *tags: str, created: float = 1.0, labels=None):
    return {
        "id": ident,
        "repo_tags": list(tags),
        "created_at": created,
        "labels": labels or {},
    }


def _cancel_run(context, run_factory, *, task: str = "write-greeting", old: bool = True):
    run = run_factory(tasks=[task], start=False)
    context.store.set_run_status(run.run_id, "CANCELLED")
    if old:
        # The stale items are made unequivocally old so the test does not
        # depend on wall-clock ordering inside a single test.
        run_dir = context.settings.run_dir(run.run_id)
        for path in [run_dir, *run_dir.rglob("*")]:
            try:
                os.utime(path, (1.0, 1.0))
            except OSError:
                pass
        with context.store._tx() as conn:
            conn.execute(
                "UPDATE runs SET created_at=1.0, updated_at=1.0, finished_at=1.0 WHERE run_id=?",
                (run.run_id,),
            )
    return context.store.get_run(run.run_id)


def _options(**overrides) -> RetentionOptions:
    values = dict(older_than_s=0.0, keep_last=0, dry_run=True)
    values.update(overrides)
    return RetentionOptions(**values)


def test_parse_duration_and_human_readable():
    assert parse_duration("30d") == 30 * 86400
    assert parse_duration("12h") == 12 * 3600
    assert parse_duration("90m") == 90 * 60
    assert parse_duration("45s") == 45
    assert parse_duration("2w") == 14 * 86400
    assert parse_duration("7200") == 7200
    assert human_duration(86400) == "1d"
    with pytest.raises(ValueError):
        parse_duration("tomorrow")


def test_dry_run_makes_no_changes(settings, context, run_factory):
    stale = _cancel_run(context, run_factory)
    artifact = context.artifacts.put_run_text(
        context.store, stale.run_id, "stale payload", "stale.txt"
    )
    blob = context.artifacts.blob_path(artifact.sha256)
    os.utime(blob, (1.0, 1.0))
    run_dir = settings.run_dir(stale.run_id)
    db_size = settings.db_path.stat().st_size

    plan = clean(settings, context.store, _options(), docker=FakeDocker())

    assert plan["dry_run"] is True
    assert stale.run_id in plan["runs"]["delete_ids"]
    assert plan["runs"]["deleted"] == []
    assert context.store.get_run(stale.run_id).run_id == stale.run_id
    assert blob.exists()
    assert run_dir.is_dir()
    assert settings.db_path.stat().st_size == db_size
    assert settings.home.is_dir()


def test_real_cleanup_removes_only_stale_owned_items(settings, context, run_factory):
    stale = _cancel_run(context, run_factory)
    stale_artifact = context.artifacts.put_run_text(
        context.store, stale.run_id, "stale payload", "stale.txt"
    )
    stale_blob = context.artifacts.blob_path(stale_artifact.sha256)
    os.utime(stale_blob, (1.0, 1.0))

    completed = run_factory(tasks=["write-greeting"])
    wait_for_run(context, completed.run_id, timeout_s=60)
    completed = context.store.get_run(completed.run_id)
    assert (completed.recovery or {}).get("bundle", {}).get("verified") is True
    bundle_dir = Path(completed.recovery["bundle"]["path"])
    assert bundle_dir.is_dir()
    complete_artifact = context.artifacts.put_run_text(
        context.store, completed.run_id, "protected payload", "protected.txt"
    )
    protected_blob = context.artifacts.blob_path(complete_artifact.sha256)
    os.utime(protected_blob, (1.0, 1.0))

    orphan_dir = settings.runs_dir / "run_orphan0000000001"
    orphan_dir.mkdir(parents=True)
    (orphan_dir / "events.jsonl").write_text("{}\n", encoding="utf-8")
    os.utime(orphan_dir, (1.0, 1.0))
    orphan_blob = settings.artifacts_dir / "blobs" / "ff" / ("f" * 64)
    orphan_blob.parent.mkdir(parents=True, exist_ok=True)
    orphan_blob.write_bytes(b"orphan")
    os.utime(orphan_blob, (1.0, 1.0))

    docker = FakeDocker(
        containers=[
            _container("c-stale", "benchy-agent-dead", "exited", managed=True),
            _container("c-live", "benchy-agent-live", "running", managed=True),
            _container("c-foreign", "postgres", "exited", managed=False),
        ],
        images=[
            _image("sha256:stale", "benchy-harness-mini-swe-agent-dead:latest"),
            _image("sha256:busy", "benchy-harness-aider-busy:latest"),
            _image("sha256:base", "python:3.12-slim"),
            _image("sha256:shared", "benchy-harness-x:latest", "python:3.11"),
        ],
        in_use={"sha256:busy"},
    )

    plan = clean(
        settings,
        context.store,
        _options(dry_run=False),
        docker=docker,
    )

    assert plan["ok"] is True, plan["errors"]
    # Stale database run and its directory are gone.
    with pytest.raises(NotFound):
        context.store.get_run(stale.run_id)
    assert not (settings.runs_dir / stale.run_id).exists()
    # Verified evidence and its referenced artifact survive.
    assert context.store.get_run(completed.run_id).run_id == completed.run_id
    assert bundle_dir.is_dir()
    assert protected_blob.exists()
    assert context.store.artifact_rows()
    # Orphan directory/blob and unreferenced artifact are gone.
    assert not orphan_dir.exists()
    assert not orphan_blob.exists()
    assert not stale_blob.exists()
    # Home/database are untouched.
    assert settings.home.is_dir()
    assert settings.db_path.is_file()
    # Only the stopped benchy-owned container and unused benchy-owned image.
    assert docker.removed_containers == ["c-stale"]
    assert docker.removed_images == ["sha256:stale"]
    assert plan["containers"]["ignored"] == 1
    assert plan["images"]["ignored"] == 2  # base image + shared foreign tag
    assert plan["images"]["kept"]


def test_active_runs_and_lease_holders_are_protected(settings, context, run_factory):
    queued = run_factory(tasks=["write-greeting"])
    assert context.store.get_run(queued.run_id).status.value in {"QUEUED", "RUNNING"}
    claim = context.store.claim_next_trial(holder_id="w-retention", node_id="node", ttl_s=300)
    assert claim is not None
    # Force the projection terminal while the lease is still active; the lease
    # must keep the run and its evidence safe.
    context.store.set_run_status(claim.trial.run_id, "CANCELLED")
    leased = claim.trial.run_id

    plan = clean(settings, context.store, _options(), docker=FakeDocker())
    reasons = {item["run_id"]: item["reason"] for item in plan["runs"]["kept"]}
    assert reasons.get(leased) == "active lease"
    assert plan["runs"]["deleted"] == []


def test_keep_last_retains_newest_terminal_runs(settings, context, run_factory):
    older = _cancel_run(context, run_factory)
    newer = _cancel_run(context, run_factory)
    # Make the ordering explicit, independent of test execution speed.
    with context.store._tx() as conn:
        conn.execute("UPDATE runs SET updated_at=2.0, finished_at=2.0 WHERE run_id=?", (newer.run_id,))
        conn.execute("UPDATE runs SET updated_at=1.0, finished_at=1.0 WHERE run_id=?", (older.run_id,))

    plan = clean(
        settings,
        context.store,
        _options(keep_last=1),
        docker=FakeDocker(),
    )
    candidates = [item["run_id"] for item in plan["runs"]["candidates"]]
    kept = {item["run_id"]: item["reason"] for item in plan["runs"]["kept"]}
    assert candidates == [older.run_id]
    assert kept.get(newer.run_id) == "keep-last"


def test_apply_rechecks_run_state_and_artifact_references(settings, context, run_factory):
    stale = _cancel_run(context, run_factory)
    artifact = context.artifacts.put_run_text(
        context.store, stale.run_id, "becomes referenced", "shared.txt"
    )
    blob = context.artifacts.blob_path(artifact.sha256)
    os.utime(blob, (1.0, 1.0))
    service = RetentionService(settings, context.store, docker=FakeDocker())
    plan = service.plan(_options())
    assert stale.run_id in plan["runs"]["delete_ids"]
    assert any(item["sha256"] == artifact.sha256 for item in plan["artifacts"]["candidates"])

    # Both change after planning: the run becomes active and an active run
    # records the same content-addressed blob.
    context.store.set_run_status(stale.run_id, "RUNNING")
    survivor = run_factory(tasks=["write-greeting"], start=False)
    context.store.record_artifact(survivor.run_id, artifact, kind="test")

    result = service.apply(plan)
    assert result["runs"]["deleted"] == []
    assert result["runs"]["skipped"]
    assert context.store.get_run(stale.run_id).run_id == stale.run_id
    assert blob.exists()
    assert result["artifacts"]["skipped"]


def test_clean_without_database_still_sweeps_orphan_directories(settings):
    orphan = settings.runs_dir / "run_nodb000000000001"
    orphan.mkdir(parents=True)
    (orphan / "events.jsonl").write_text("{}\n", encoding="utf-8")
    os.utime(orphan, (1.0, 1.0))
    assert not settings.db_path.exists()

    plan = clean(settings, None, _options(dry_run=False), docker=FakeDocker())

    assert plan["ok"] is True
    assert [item["run_id"] for item in plan["runs"]["deleted"]] == [orphan.name]
    assert not orphan.exists()
    assert settings.home.is_dir()
    assert not settings.db_path.exists()


def test_unknown_and_unowned_docker_objects_are_untouched(settings, context):
    docker = FakeDocker(
        containers=[
            _container("c-unknown", "some-database", "exited", managed=False),
            _container("c-unlabelled", "benchy-fake", "exited", managed=False),
            _container("c-other-label", "benchy-other", "exited", managed=False),
        ],
        images=[
            _image("sha256:base", "ubuntu:24.04"),
            _image("sha256:prefix-only", "benchy-not-a-harness-image:latest"),
        ],
    )
    plan = clean(settings, context.store, _options(dry_run=False), docker=docker)
    assert plan["containers"]["candidates"] == []
    assert plan["images"]["candidates"] == []
    assert plan["containers"]["ignored"] == 3
    assert plan["images"]["ignored"] == 2
    assert docker.removed_containers == []
    assert docker.removed_images == []


def test_container_and_image_ownership_helpers():
    assert container_is_owned(_container("c1", "benchy-x", "exited", managed=True))
    assert not container_is_owned(_container("c2", "x", "exited", managed=True))
    assert not container_is_owned(_container("c3", "benchy-x", "exited", managed=False))
    assert image_is_owned(_image("i1", "benchy-harness-x:latest"))
    assert not image_is_owned(_image("i2", "python:3.12"))
    assert not image_is_owned(_image("i3", "benchy-harness-x:latest", "python:3.12"))
    assert not image_is_owned(_image("i4", "<none>:<none>"))
    # Derived execution images (git layer per base image id) are managed too.
    assert image_is_owned(_image("i5", "benchy-git-0123456789abcdef:latest"))
    assert image_is_owned(
        _image("i6", "benchy-git-0123456789abcdef:latest", "benchy-harness-x:latest")
    )
    assert not image_is_owned(
        _image("i7", "benchy-git-0123456789abcdef:latest", "python:3.12")
    )
    assert not image_is_owned(_image("i8", "benchy-gitnotderived:latest"))


def test_stale_derived_git_image_is_swept_but_a_live_one_is_protected(settings, context):
    docker = FakeDocker(
        images=[
            _image("sha256:git-stale", "benchy-git-0123456789abcdef:latest"),
            _image("sha256:git-busy", "benchy-git-fedcba9876543210:latest"),
            _image(
                "sha256:git-shared",
                "benchy-git-aabbccddeeff0011:latest",
                "python:3.12-slim",
            ),
        ],
        in_use={"sha256:git-busy"},
    )

    plan = clean(settings, context.store, _options(dry_run=False), docker=docker)

    assert plan["ok"] is True, plan["errors"]
    assert [item["id"] for item in plan["images"]["deleted"]] == ["sha256:git-stale"]
    assert docker.removed_images == ["sha256:git-stale"]
    kept = {item["id"]: item["reason"] for item in plan["images"]["kept"]}
    assert kept.get("sha256:git-busy") == "used by a container"
    # The derived image that also carries a foreign tag stays ignored.
    assert plan["images"]["ignored"] == 1


class _RecordingDockerRunner:
    """Minimal ``docker`` CLI double for the real DockerInventory adapter."""

    def __init__(self, *, repo_tags, in_use=False):
        self.repo_tags = list(repo_tags)
        self.in_use = in_use
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args, timeout=60):
        self.calls.append(args)
        if args[:2] == ("image", "inspect"):
            payload = [
                {
                    "Id": args[2],
                    "RepoTags": self.repo_tags,
                    "Config": {"Labels": {}},
                    "Created": "2026-01-01T00:00:00Z",
                }
            ]
            return SimpleNamespace(returncode=0, stdout=json.dumps(payload), stderr="")
        if args[:1] == ("ps",):
            return SimpleNamespace(
                returncode=0, stdout="c-live\n" if self.in_use else "", stderr=""
            )
        if args[:2] == ("image", "rm"):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=1, stdout="", stderr=f"unexpected call {args}")


def test_remove_image_owns_derived_git_tags_and_refuses_live_usage():
    runner = _RecordingDockerRunner(repo_tags=["benchy-git-0123456789abcdef:latest"])
    assert DockerInventory(runner=runner).remove_image("sha256:derived") is True
    assert ("image", "rm", "sha256:derived") in runner.calls

    busy = _RecordingDockerRunner(
        repo_tags=["benchy-git-0123456789abcdef:latest"], in_use=True
    )
    assert DockerInventory(runner=busy).remove_image("sha256:derived") is False
    assert ("image", "rm", "sha256:derived") not in busy.calls


def test_check_disk_warn_error_and_unknown(tmp_path):
    home = tmp_path / "home"
    home.mkdir()

    def stat(free_gb: float, total_gb: float = 100.0):
        return SimpleNamespace(
            f_blocks=int(total_gb * 1024**3),
            f_frsize=1,
            f_bavail=int(free_gb * 1024**3),
        )

    warn = check_disk(home, warn_gb=10, error_gb=2, statvfs=lambda _p: stat(5))
    assert warn.level == "warn"
    assert "low disk" in warn.message
    assert warn.ok is True

    error = check_disk(home, warn_gb=10, error_gb=2, statvfs=lambda _p: stat(1))
    assert error.level == "error"
    assert "refusing to start a run" in error.message
    assert error.ok is False

    ok = check_disk(home, warn_gb=10, error_gb=2, statvfs=lambda _p: stat(50))
    assert ok.level == "ok"

    unknown = check_disk(
        home,
        statvfs=lambda _p: (_ for _ in ()).throw(OSError("no statvfs")),
    )
    assert unknown.level == "unknown"
    assert unknown.ok is True


def test_disk_preflight_uses_settings_thresholds(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    settings = SimpleNamespace(home=home, disk_warn_gb=50.0, disk_error_gb=20.0)
    status = disk_preflight(
        settings,
        statvfs=lambda _p: SimpleNamespace(
            f_blocks=100 * 1024**3, f_frsize=1, f_bavail=30 * 1024**3
        ),
    )
    assert status.level == "warn"
    status = disk_preflight(
        settings,
        statvfs=lambda _p: SimpleNamespace(
            f_blocks=100 * 1024**3, f_frsize=1, f_bavail=10 * 1024**3
        ),
    )
    assert status.level == "error"


def test_run_service_records_disk_warning(settings, context, run_factory, monkeypatch):
    run = run_factory(tasks=["write-greeting"], start=False)
    monkeypatch.setattr(
        "benchy.retention.check_disk",
        lambda *args, **kwargs: DiskStatus(
            path=str(settings.home),
            total_bytes=100,
            free_bytes=5,
            level="warn",
            message="low disk: 5 GB free",
        ),
    )
    started = context.runs.start(run.run_id)
    assert started.status.value in {"QUEUED", "RUNNING"}
    assert context.store.get_run(run.run_id).recovery["disk"]["level"] == "warn"
    kinds = [event.kind for event in context.store.list_events(run.run_id)]
    assert "run.disk_warning" in kinds


def test_run_service_refuses_to_start_below_error_threshold(
    settings, context, run_factory, monkeypatch
):
    run = run_factory(tasks=["write-greeting"], start=False)
    monkeypatch.setattr(
        "benchy.retention.check_disk",
        lambda *args, **kwargs: DiskStatus(
            path=str(settings.home),
            total_bytes=100,
            free_bytes=1,
            level="error",
            message="critically low disk: 1 GB free",
        ),
    )
    with pytest.raises(ValidationError) as exc:
        context.runs.start(run.run_id)
    assert "not enough free disk" in str(exc.value)
    stored = context.store.get_run(run.run_id)
    assert stored.status.value == "PLANNED"
    assert context.store.list_trials(run.run_id) == []
    kinds = [event.kind for event in context.store.list_events(run.run_id)]
    assert "run.disk_blocked" in kinds


def test_summarize_is_plain_text(settings, context):
    plan = clean(settings, context.store, _options(), docker=FakeDocker())
    text = summarize(plan)
    assert "Benchy clean (dry run" in text
    assert "never deleted:" in text
    assert "artifact blobs referenced by any surviving run" in text
    json.dumps(plan, sort_keys=True)  # the plan is JSON-serialisable
