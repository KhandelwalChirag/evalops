from __future__ import annotations

import json
import sqlite3
import time

import pytest

from benchy.domain import Artifact, Checkpoint, Trial
from benchy.errors import Conflict, NotFound
from benchy.hashing import sha256_bytes
from benchy.states import TrialState
from benchy.store import Store


def test_event_store_is_monotonic_and_mirrored(settings, context):
    # Events do not require a runs row; a stream id is enough for evidence.
    e1 = context.store.append_event("run_eventtest", "run.created", {"n": 1})
    e2 = context.store.append_event("run_eventtest", "trial.state", {"to": "RUNNING"}, trial_id="trial_x")
    assert (e1.seq, e2.seq) == (1, 2)
    events = context.store.list_events("run_eventtest")
    assert [e.seq for e in events] == [1, 2]
    path = settings.run_events_path("run_eventtest")
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    assert [line["seq"] for line in lines] == [1, 2]


def test_idempotency_roundtrip_and_conflict(context):
    context.store.save_idempotent("k1", "runs", "hash-a", {"run_id": "run_a"}, status_code=201)
    found = context.store.get_idempotent("k1", "runs", "hash-a")
    assert found["body"]["run_id"] == "run_a"
    with pytest.raises(Conflict):
        context.store.get_idempotent("k1", "runs", "hash-b")


def test_lease_claim_fencing_and_requeue(context, run_factory, monkeypatch):
    run = run_factory(
        tasks=["add-two-numbers"],
        concurrency={"max_trials": 1, "max_per_node": 1},
    )
    claim = context.store.claim_next_trial(holder_id="w1", node_id="node", ttl_s=5)
    assert claim is not None
    assert claim.trial.state is TrialState.PROVISIONING
    # The run's max_trials=1 is respected: no second active trial.
    assert context.store.claim_next_trial(holder_id="w2", node_id="node", ttl_s=5) is None
    # A stale worker cannot write.
    assert context.store.set_trial_state(
        claim.trial.trial_id, TrialState.READY, fence=claim.lease.fence + 1
    ) is False
    assert context.store.set_trial_state(
        claim.trial.trial_id, TrialState.READY, fence=claim.lease.fence
    ) is True
    assert context.store.heartbeat(claim.lease.lease_id, claim.lease.fence, ttl_s=5)
    # Move the clock past TTL and let the reaper requeue the trial.
    future = time.time() + 100
    monkeypatch.setattr("benchy.store.now", lambda: future)
    expired = context.store.expire_leases(max_infra_retries=2)
    assert expired and expired[0]["trial_id"] == claim.trial.trial_id
    trial = context.store.get_trial(claim.trial.trial_id)
    assert trial.state is TrialState.PENDING
    attempts = context.store.list_attempts(trial.trial_id)
    assert attempts[-1].state == "INTERRUPTED"


def test_active_lease_revocation_requeues(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], concurrency={"max_trials": 1})
    claim = context.store.claim_next_trial(holder_id="w1", node_id="node", ttl_s=5)
    assert claim
    recovered = context.store.revoke_active_leases(reason="worker crashed")
    assert recovered
    assert context.store.get_trial(claim.trial.trial_id).state is TrialState.PENDING
    assert context.store.active_lease(claim.trial.trial_id) is None


def test_run_status_cannot_be_reused_with_different_measurement(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"], start=False)
    other = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=run.spec.harness_manifest_id,
        arms=[{"benchmark_version_id": run.spec.arms[0].benchmark_version_id, "model_ids": ["mystery-model"]}],
        benchmark_version_id=run.spec.arms[0].benchmark_version_id,
        task_ids=["write-greeting"],
    )
    assert other.run_id != run.run_id


def test_active_run_ids_include_unfinished_and_leased_runs(context, run_factory):
    planned = run_factory(tasks=["write-greeting"], start=False)
    assert context.store.get_run(planned.run_id).status.value == "PLANNED"
    active = context.store.active_run_ids()
    assert planned.run_id in active

    queued = run_factory(tasks=["add-two-numbers"])
    claim = context.store.claim_next_trial(holder_id="w", node_id="node", ttl_s=60)
    assert claim is not None
    context.store.set_run_status(claim.trial.run_id, "CANCELLED")
    assert claim.trial.run_id in context.store.active_run_ids()


def test_delete_run_cascades_and_artifacts_are_reference_counted(context, run_factory):
    run = run_factory(tasks=["write-greeting"], start=False)
    context.store.append_event(run.run_id, "test.event", {"n": 1})
    artifact = context.artifacts.put_text("retention payload", "retention.txt")
    context.store.record_artifact(run.run_id, artifact, kind="test")
    assert context.store.artifact_usage()[artifact.sha256] == {run.run_id}

    counts = context.store.delete_run(run.run_id)
    assert counts["runs"] == 1
    assert counts["events"] >= 1
    assert counts["run_artifacts"] == 1
    with pytest.raises(NotFound):
        context.store.get_run(run.run_id)
    assert run.run_id not in {item.run_id for item in context.store.list_all_runs()}
    assert artifact.sha256 not in context.store.artifact_usage()
    assert any(row["sha256"] == artifact.sha256 for row in context.store.artifact_rows())

    assert context.store.delete_artifacts([artifact.sha256]) == 1
    assert not any(row["sha256"] == artifact.sha256 for row in context.store.artifact_rows())


def test_delete_harness_cascades_its_gate_attempts(context, frozen_harness):
    """A deleted harness must not strand rows in the append-only attempt log.

    `retry_gates` renames a manifest id and deletes the old row; if the delete
    left the attempts behind, they would be orphaned under an id no harness
    owns any more.
    """
    manifest_id = frozen_harness.manifest_id
    assert context.store.list_harness_gate_attempts(manifest_id), "scan recorded no attempt"

    context.store.delete_harness(manifest_id)

    with pytest.raises(NotFound):
        context.store.get_harness(manifest_id)
    assert context.store.list_harness_gate_attempts(manifest_id) == []


def test_run_id_is_stable_with_idempotency_key(context, run_factory, frozen_harness, builtins):
    bmv = builtins["terminal_bench"]
    kwargs = dict(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
        idempotency_key="same-key",
    )
    first = context.runs.create(**kwargs)
    second = context.runs.create(**kwargs)
    assert first.run_id == second.run_id
    kwargs["task_ids"] = ["add-two-numbers"]
    with pytest.raises(Conflict):
        context.runs.create(**kwargs)


# -- checkpoint write ordering (host clock must not decide "latest") ---------


def _ckpt(
    trial_id: str, *, kind: str, created_at: float, tag: str
) -> Checkpoint:
    checkpoint = Checkpoint.create(
        trial_id=trial_id,
        run_id="run_repro",
        attempt=1,
        env_digest="env" * 8,
        manifest_hash="man" * 8,
        kind=kind,
        state={"phase": kind, "tag": tag},
        workspace={"kind": "fsdiff", "artifact_sha": tag, "file_count": 1},
        resume_mode="trial_boundary",
    )
    checkpoint.created_at = created_at
    return checkpoint


def test_latest_checkpoint_follows_write_order_not_wall_clock(context):
    trial_id = "tr_repro"
    baseline = context.store.save_checkpoint(
        _ckpt(trial_id, kind="BASELINE", created_at=2000.0, tag="baseline")
    )
    post = context.store.save_checkpoint(
        _ckpt(trial_id, kind="POST_AGENT", created_at=1000.0, tag="post-agent")
    )
    assert baseline.checkpoint_id != post.checkpoint_id
    latest = context.store.latest_checkpoint(trial_id)
    assert latest is not None
    # The clock stepped backwards between the two captures; "latest" is still
    # the last one written, not the one with the larger timestamp.
    assert latest.checkpoint_id == post.checkpoint_id
    assert latest.kind == "POST_AGENT"
    # A future double allocation must fail loudly, not silently mis-order.
    with sqlite3.connect(str(context.settings.db_path)) as raw:
        index_sql = raw.execute(
            "SELECT sql FROM sqlite_master WHERE type='index' "
            "AND name='idx_checkpoints_seq'"
        ).fetchone()
    assert index_sql is not None
    assert "UNIQUE" in index_sql[0]


def test_latest_checkpoint_orders_by_write_sequence(context):
    """Two captures stamped with the same instant: the later write wins.

    A coarse or frozen clock makes ``created_at`` a tie, and on a tie the old
    ``ORDER BY created_at DESC`` fell back to the first row in scan order, i.e.
    the *older* snapshot. Dependency-free proof that write order -- not the
    timestamp -- decides "latest".
    """
    trial_id = "tr_tie"
    first = context.store.save_checkpoint(
        _ckpt(trial_id, kind="BASELINE", created_at=1500.0, tag="baseline")
    )
    second = context.store.save_checkpoint(
        _ckpt(trial_id, kind="POST_AGENT", created_at=1500.0, tag="post-agent")
    )
    assert first.checkpoint_id != second.checkpoint_id
    assert first.created_at == second.created_at
    latest = context.store.latest_checkpoint(trial_id)
    assert latest is not None
    assert latest.checkpoint_id == second.checkpoint_id
    assert latest.kind == "POST_AGENT"
    # The inventory stays in insertion order for the same reason.
    inventory = context.store.list_checkpoints("run_repro")
    assert [item.checkpoint_id for item in inventory] == [
        first.checkpoint_id,
        second.checkpoint_id,
    ]


def test_resaving_a_checkpoint_keeps_its_sequence(context):
    trial_id = "tr_repro"
    first = context.store.save_checkpoint(
        _ckpt(trial_id, kind="BASELINE", created_at=3000.0, tag="baseline")
    )
    second = context.store.save_checkpoint(
        _ckpt(trial_id, kind="POST_AGENT", created_at=2000.0, tag="post-agent")
    )
    # An identical content-hash snapshot can legitimately be captured again.
    # Re-writing the old snapshot must not make it "latest" and must not
    # duplicate the row.
    context.store.save_checkpoint(first)
    latest = context.store.latest_checkpoint(trial_id)
    assert latest is not None
    assert latest.checkpoint_id == second.checkpoint_id
    inventory = context.store.list_checkpoints("run_repro")
    assert [item.checkpoint_id for item in inventory] == [
        first.checkpoint_id,
        second.checkpoint_id,
    ]


_PRE_FIX_CHECKPOINTS_SCHEMA = """
CREATE TABLE checkpoints (
  checkpoint_id TEXT PRIMARY KEY,
  trial_id TEXT NOT NULL,
  run_id TEXT NOT NULL,
  attempt INTEGER NOT NULL,
  env_digest TEXT NOT NULL DEFAULT '',
  manifest_hash TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL,
  state_json TEXT NOT NULL DEFAULT '{}',
  workspace_json TEXT NOT NULL DEFAULT '{}',
  resume_mode TEXT NOT NULL DEFAULT 'none',
  created_at REAL NOT NULL
);
"""


# -- setup job ordering ----------------------------------------------------
#
# The API reports "the" job of a setup session from ``get_setup_job_for_session``.
# Ordering those rows by ``created_at`` made the answer depend on the wall clock:
# WSL2 under load can step ``time.time()`` backwards between a cancel and the
# retry, and the retry response then reported the cancelled job's id even though
# a second job had been created. Insert order is the only total order here.


def _setup_job(job_id, *, status, created_at, session_id="setup_order"):
    return {
        "job_id": job_id,
        "session_id": session_id,
        "project_id": "proj_order",
        "status": status,
        "phase": status,
        "created_at": created_at,
        "updated_at": created_at,
    }


def test_current_setup_job_follows_insert_order_not_the_wall_clock(context):
    context.store.create_setup_job(
        _setup_job("setup_first", status="cancelled", created_at=200.0)
    )
    context.store.create_setup_job(
        _setup_job("setup_second", status="queued", created_at=100.0)
    )
    # The retry job was inserted last but is stamped 100s "earlier"; the session
    # must still report it, or a retried setup looks like an id reuse.
    assert (
        context.store.get_setup_job_for_session("setup_order")["job_id"]
        == "setup_second"
    )
    assert (
        context.store.get_setup_job_for_session("setup_order", active_only=True)[
            "job_id"
        ]
        == "setup_second"
    )


def test_saving_a_setup_job_keeps_its_position_in_the_session_history(context):
    first = context.store.create_setup_job(
        _setup_job("setup_first", status="cancelled", created_at=200.0)
    )[0]
    context.store.create_setup_job(
        _setup_job("setup_second", status="cancelled", created_at=100.0)
    )
    saved = context.store.save_setup_job({**first, "phase_detail": "audited"})
    assert saved["phase_detail"] == "audited"
    assert (
        context.store.get_setup_job_for_session("setup_order")["job_id"]
        == "setup_second"
    )


_PRE_SEQ_SETUP_JOBS_SCHEMA = """
CREATE TABLE setup_jobs (
  job_id TEXT PRIMARY KEY,
  session_id TEXT NOT NULL,
  project_id TEXT NOT NULL,
  status TEXT NOT NULL,
  phase TEXT NOT NULL DEFAULT 'queued',
  phase_detail TEXT NOT NULL DEFAULT '',
  reason TEXT NOT NULL DEFAULT '',
  attempt INTEGER NOT NULL DEFAULT 0,
  max_attempts INTEGER NOT NULL DEFAULT 2,
  cancel_requested INTEGER NOT NULL DEFAULT 0,
  cancel_reason TEXT NOT NULL DEFAULT '',
  holder_id TEXT NOT NULL DEFAULT '',
  lease_expires_at REAL,
  created_at REAL NOT NULL,
  updated_at REAL NOT NULL,
  started_at REAL,
  finished_at REAL,
  error_json TEXT NOT NULL DEFAULT '{}',
  result_json TEXT NOT NULL DEFAULT '{}',
  phases_json TEXT NOT NULL DEFAULT '[]'
);
"""


def test_old_database_migrates_checkpoint_sequence_from_rowid(settings):
    settings.ensure()
    baseline = _ckpt("tr_legacy", kind="BASELINE", created_at=2000.0, tag="baseline")
    post = _ckpt("tr_legacy", kind="POST_AGENT", created_at=1000.0, tag="post-agent")
    raw = sqlite3.connect(str(settings.db_path))
    try:
        raw.executescript(_PRE_FIX_CHECKPOINTS_SCHEMA)
        raw.executemany(
            "INSERT INTO checkpoints(checkpoint_id,trial_id,run_id,attempt,env_digest,"
            "manifest_hash,kind,state_json,workspace_json,resume_mode,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    item.checkpoint_id,
                    item.trial_id,
                    item.run_id,
                    item.attempt,
                    item.env_digest,
                    item.manifest_hash,
                    item.kind,
                    json.dumps(item.state),
                    json.dumps(item.workspace),
                    item.resume_mode,
                    item.created_at,
                )
                for item in (baseline, post)
            ],
        )
        raw.commit()
    finally:
        raw.close()

    store = Store(settings)
    try:
        # Pre-fix insertion order is recovered from rowid: 1..n.
        with sqlite3.connect(str(settings.db_path)) as check:
            seqs = [
                row[0]
                for row in check.execute("SELECT seq FROM checkpoints ORDER BY seq")
            ]
        assert seqs == [1, 2]
        latest = store.latest_checkpoint("tr_legacy")
        assert latest is not None
        assert latest.checkpoint_id == post.checkpoint_id
    finally:
        store.close()

    # Re-opening an already migrated database must be a no-op.
    store = Store(settings)
    try:
        with sqlite3.connect(str(settings.db_path)) as check:
            seqs = [
                row[0]
                for row in check.execute("SELECT seq FROM checkpoints ORDER BY seq")
            ]
        assert seqs == [1, 2]
    finally:
        store.close()


def test_old_database_migrates_setup_job_sequence_from_rowid(settings):
    """A pre-``seq`` home must keep its historical job order after upgrade."""
    # Imported here so this test owns its own legacy-DB setup and does not
    # collide with the checkpoint sequence migration in the same file.
    import sqlite3

    from benchy.store import Store

    settings.ensure()
    raw = sqlite3.connect(str(settings.db_path))
    try:
        raw.executescript(_PRE_SEQ_SETUP_JOBS_SCHEMA)
        raw.executemany(
            "INSERT INTO setup_jobs(job_id,session_id,project_id,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            [
                ("setup_legacy_first", "setup_legacy", "proj_order", "cancelled", 200.0, 200.0),
                ("setup_legacy_retry", "setup_legacy", "proj_order", "queued", 100.0, 100.0),
            ],
        )
        raw.commit()
    finally:
        raw.close()

    store = Store(settings)
    try:
        current = store.get_setup_job_for_session("setup_legacy")
        assert current is not None
        # The retry was inserted second with a smaller timestamp; after the
        # backfill it must still be the session's current job.
        assert current["job_id"] == "setup_legacy_retry"
        with sqlite3.connect(str(settings.db_path)) as check:
            seq = dict(check.execute("SELECT job_id, seq FROM setup_jobs").fetchall())
        assert seq == {"setup_legacy_first": 1, "setup_legacy_retry": 2}
    finally:
        store.close()


def test_half_migrated_setup_job_sequence_is_repaired_not_fatal(settings):
    """An interrupted legacy migration must not brick the home database.

    The first cut of the ``seq`` migration committed the ALTER on its own, so a
    crash before the backfill left ``seq`` present, every row at 0 and no
    ``idx_setup_jobs_seq``. On that database ``CREATE UNIQUE INDEX`` raised
    ``sqlite3.IntegrityError`` from ``Store.__init__`` on every start, i.e. the
    CLI could not open its own home. Opening must repair the column instead.
    """
    import sqlite3

    from benchy.store import Store

    settings.ensure()
    raw = sqlite3.connect(str(settings.db_path))
    try:
        raw.executescript(_PRE_SEQ_SETUP_JOBS_SCHEMA)
        raw.execute(
            "ALTER TABLE setup_jobs ADD COLUMN seq INTEGER NOT NULL DEFAULT 0"
        )
        raw.executemany(
            "INSERT INTO setup_jobs(job_id,session_id,project_id,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            [
                ("setup_legacy_first", "setup_legacy", "proj_order", "cancelled", 200.0, 200.0),
                ("setup_legacy_retry", "setup_legacy", "proj_order", "queued", 100.0, 100.0),
            ],
        )
        raw.commit()
        # The exact interrupted state: column present, no unique index yet.
        assert (
            raw.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type='index' AND name='idx_setup_jobs_seq'"
            ).fetchone()
            is None
        )
    finally:
        raw.close()

    store = Store(settings)
    try:
        current = store.get_setup_job_for_session("setup_legacy")
        assert current is not None
        assert current["job_id"] == "setup_legacy_retry"
    finally:
        store.close()

    with sqlite3.connect(str(settings.db_path)) as check:
        seq = dict(check.execute("SELECT job_id, seq FROM setup_jobs").fetchall())
        assert seq == {"setup_legacy_first": 1, "setup_legacy_retry": 2}
        assert (
            check.execute(
                "SELECT 1 FROM sqlite_master"
                " WHERE type='index' AND name='idx_setup_jobs_seq'"
            ).fetchone()
            is not None
        )
    # The repair is idempotent: a second start opens and leaves the order alone.
    reopened = Store(settings)
    try:
        current = reopened.get_setup_job_for_session("setup_legacy")
        assert current is not None
        assert current["job_id"] == "setup_legacy_retry"
    finally:
        reopened.close()


def test_run_artifacts_keep_their_own_name_when_two_runs_share_a_blob(context):
    # `artifacts` is a global content-addressed index: one row per sha256, named
    # after the first run that stored those bytes. The per-run name lives in
    # `run_artifacts`, so a later run that stores identical bytes under its own
    # trial path must read its own name back -- not the earlier run's.
    data = b"diff --git a/x b/x\n+hello\n"
    sha = sha256_bytes(data)
    first = Artifact(sha256=sha, name="trial/trial_AAA/patch", size=len(data))
    second = Artifact(sha256=sha, name="trial/trial_BBB/patch", size=len(data))
    context.store.record_artifact("run_first", first, kind="patch")
    context.store.record_artifact("run_second", second, kind="patch")

    assert [row["name"] for row in context.store.list_artifacts("run_first")] == [
        "trial/trial_AAA/patch"
    ]
    rows = context.store.list_artifacts("run_second")
    assert [row["name"] for row in rows] == ["trial/trial_BBB/patch"]
    assert rows[0]["sha256"] == sha
    assert rows[0]["kind"] == "patch"
    assert rows[0]["size"] == len(data)
    assert context.store.get_artifact("run_second", sha)["name"] == "trial/trial_BBB/patch"

