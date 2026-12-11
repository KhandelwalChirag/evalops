"""Regression: two finalizers must seal one run, in one process or two.

The live store (``BENCHY_HOME=/home/devstop/.benchy``) had two runs whose
``runs.status`` is ``FAILED`` while the sealed report in the same row says
``COMPLETED`` with every task PASS.  Both runs finished twice, 13-30 ms apart:
one finalizer exported into ``runs/<id>/bundle`` while the other verified it,
the verifier saw a half-written bundle, recorded ``FAILED`` -- terminal in
``RUN_TRANSITIONS`` -- and that write outlived the COMPLETED report the other
finalizer sealed (``run_29f0d35676127326``, ``run_b6cbd17614c5c805``).

The lock in ``RunService`` was per-process, and per *instance*, so it excluded
neither a second process nor another service object.  These tests pin the
cross-process lock and the single-write seal.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

import benchy
from benchy.filelock import exclusive_file_lock
from benchy.states import RunStatus, TrialState

REPO_ROOT = Path(benchy.__file__).resolve().parent.parent


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    # The shared venv's editable install points at the main checkout; make the
    # child import this tree's code (the branch under test) instead.
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(REPO_ROOT), env.get("PYTHONPATH", "")) if part
    )
    env["BENCHY_EXPECT_ROOT"] = str(REPO_ROOT)
    return env


def _run_child(script: Path, *args: str, timeout: float = 240.0) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, str(script), *args],
        cwd=str(REPO_ROOT),
        env=_child_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def _wait_for(path: Path, timeout: float) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {path}")


def _terminal_unfinalized_run(context, run_factory) -> str:
    """A run whose trials are all terminal and whose finalize never happened."""
    run = run_factory(tasks=["add-two-numbers"], trials_per_task=1)
    context.worker.drain(timeout_s=60)
    run_id = run.run_id
    trials = context.store.list_trials(run_id)
    assert trials and all(
        t.state in {TrialState.VERDICT, TrialState.DEAD} for t in trials
    ), [t.state for t in trials]
    with context.store._tx() as c:  # noqa: SLF001 - simulation of the crash window
        c.execute(
            "UPDATE runs SET status='RUNNING', report_json='', report_md='', "
            "report_html='', summary_json='{}', recovery_json='{}', "
            "finished_at=NULL WHERE run_id=?",
            (run_id,),
        )
    shutil.rmtree(context.settings.run_bundle_dir(run_id), ignore_errors=True)
    return run_id


_RACE_CHILD = r'''
import json, os, shutil, sys, time
from pathlib import Path

import benchy

expect = os.environ.get("BENCHY_EXPECT_ROOT", "")
here = str(Path(benchy.__file__).resolve())
assert not expect or here.startswith(expect), f"wrong benchy: {here}"

home, run_id, role, marker_dir = sys.argv[1], sys.argv[2], sys.argv[3], Path(sys.argv[4])

from benchy.config import Settings
from benchy.context import AppContext

settings = Settings.load(home)
ctx = AppContext.create(settings, runtime="simulated")

def wait(name, timeout):
    target = marker_dir / name
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if target.exists():
            return True
        time.sleep(0.01)
    return False

def mark(name):
    (marker_dir / name).write_text("1")

original = ctx.evidence.export_bundle

if role == "first":
    def hooked(*args, **kwargs):
        out = original(*args, **kwargs)
        mark("first-exported")
        # Under the fix the other finalizer is parked on the file lock and
        # never removes the bundle; time out and finish normally.
        wait("bundle-removed", 2.0)
        return out
    ctx.evidence.export_bundle = hooked
elif role == "second":
    def hooked(*args, **kwargs):
        # The old finalizer had no cross-process exclusion: it could delete
        # (or half rewrite) the bundle the other process was verifying.
        shutil.rmtree(settings.run_bundle_dir(run_id), ignore_errors=True)
        mark("bundle-removed")
        time.sleep(0.3)
        return original(*args, **kwargs)
    ctx.evidence.export_bundle = hooked
    mark("second-ready")
    wait("first-exported", 120.0)

try:
    run = ctx.runs.finalize(run_id)
    print(json.dumps({"status": run.status.value}))
finally:
    ctx.close()
'''


def test_two_processes_finalizing_one_run_seal_it_exactly_once(
    context, run_factory, tmp_path
):
    run_id = _terminal_unfinalized_run(context, run_factory)
    base_seq = max(
        (e.seq for e in context.store.list_events(run_id, limit=100000)), default=0
    )
    markers = tmp_path / "markers"
    markers.mkdir()
    script = tmp_path / "finalize_child.py"
    script.write_text(_RACE_CHILD, encoding="utf-8")

    second = _run_child(script, str(context.settings.home), run_id, "second", str(markers))
    first = None
    try:
        _wait_for(markers / "second-ready", timeout=120.0)
        first = _run_child(script, str(context.settings.home), run_id, "first", str(markers))
        out_first, err_first = first.communicate(timeout=240.0)
        out_second, err_second = second.communicate(timeout=240.0)
    finally:
        for proc in (first, second):
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.communicate()

    assert first is not None and first.returncode == 0, err_first
    assert second.returncode == 0, err_second
    assert json.loads(out_first.strip().splitlines()[-1])["status"] == "COMPLETED"
    assert json.loads(out_second.strip().splitlines()[-1])["status"] == "COMPLETED"

    events = context.store.list_events(run_id, after_seq=base_seq, limit=100000)
    finished = [e for e in events if e.kind == "run.finished"]
    manifests = [e for e in events if e.kind == "evidence.manifest"]
    assert len(finished) == 1, [e.data for e in finished]
    assert len(manifests) == 1, [e.data for e in manifests]

    final = context.store.get_run(run_id)
    report = context.store.get_report(run_id)
    assert final.status is RunStatus.COMPLETED
    assert report["json"]["run"]["status"] == final.status.value
    bundle = (final.recovery or {}).get("bundle") or {}
    assert bundle.get("verified") is True, bundle
    verification = context.evidence.verify_bundle(bundle["path"], check_secrets=True)
    assert verification.ok, verification.errors


_LOCK_PROBE = r'''
import os, sys
from pathlib import Path

import benchy

expect = os.environ.get("BENCHY_EXPECT_ROOT", "")
here = str(Path(benchy.__file__).resolve())
assert not expect or here.startswith(expect), f"wrong benchy: {here}"

from benchy.errors import Conflict
from benchy.filelock import exclusive_file_lock

lock_path, outcome = sys.argv[1], Path(sys.argv[2])
try:
    with exclusive_file_lock(lock_path, timeout_s=0.4):
        outcome.write_text("acquired")
except Conflict:
    outcome.write_text("blocked")
'''


def test_exclusive_file_lock_excludes_another_process(tmp_path):
    lock_path = tmp_path / "locks" / "finalize-run.lock"
    outcome = tmp_path / "outcome.txt"
    probe = tmp_path / "probe.py"
    probe.write_text(_LOCK_PROBE, encoding="utf-8")

    with exclusive_file_lock(lock_path):
        blocked = _run_child(probe, str(lock_path), str(outcome), timeout=120.0)
        _, err = blocked.communicate(timeout=120.0)
        assert blocked.returncode == 0, err
        assert outcome.read_text().strip() == "blocked"

    acquired = _run_child(probe, str(lock_path), str(outcome), timeout=120.0)
    _, err = acquired.communicate(timeout=120.0)
    assert acquired.returncode == 0, err
    assert outcome.read_text().strip() == "acquired"


def test_seal_writes_status_and_report_in_one_update(context, run_factory):
    """A reader never sees a terminal status without the matching report."""
    run_id = _terminal_unfinalized_run(context, run_factory)
    context.runs.finalize(run_id)
    final = context.store.get_run(run_id)
    report = context.store.get_report(run_id)
    assert final.status is RunStatus.COMPLETED
    assert report["json"] is not None
    assert report["json"]["run"]["status"] == final.status.value
    assert report["md"]
