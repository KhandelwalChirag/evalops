"""OSS-001: guided setup start is a durable, asynchronous job.

The start call must return 202 immediately even when onboarding is blocked in
an arbitrarily slow step (the ticket's >5-minute clone/gates path). The worker
owns the phases, the session row is the truth the UI resumes from, and cancel /
retry / duplicate-start are idempotent.

Every test uses the fixture repository and the simulated runtime. The slow path
is injected by wrapping the real onboarding service, so no test waits five
minutes, clones from the network, or calls a real model.
"""

from __future__ import annotations

import threading
import time

from benchy.errors import ValidationError
from benchy.states import RunStatus


def _create(api_client, builtins, **overrides):
    bmv = builtins["terminal_bench"]
    body = {
        "repo_url": "fixture://demo-harness",
        "benchmark_version_ids": [bmv.benchmark_version_id],
        "scope": "subset",
        "task_ids": [bmv.task_ids[0]],
        "model_ref": "fixture-model",
        "assistant_harness": "builtin",
        "trials_per_task": 1,
        "verification_repeats": 2,
        "max_usd": 5.0,
        "max_wall_clock_s": 600,
    }
    body.update(overrides)
    response = api_client.post("/api/v1/setup/sessions", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _session(api_client, session_id):
    response = api_client.get(f"/api/v1/setup/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _wait_for(predicate, *, timeout: float = 30.0, interval: float = 0.03):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError("condition was not reached before the timeout")


def _drain_in_background(context, *, timeout_s: float = 90.0):
    thread = threading.Thread(
        target=context.worker.drain,
        kwargs={"timeout_s": timeout_s},
        daemon=True,
    )
    thread.start()
    return thread


def _block_gates(monkeypatch, context):
    """Inject an unbounded onboarding step that the test releases explicitly."""
    entered = threading.Event()
    release = threading.Event()
    real_scan = context.onboarding.start_scan

    def slow_scan(**kwargs):
        entered.set()
        assert release.wait(timeout=30), "test never released the slow onboarding step"
        return real_scan(**kwargs)

    monkeypatch.setattr(context.onboarding, "start_scan", slow_scan)
    return entered, release


def test_start_returns_202_immediately_and_is_durable(api_client, context, builtins):
    session = _create(api_client, builtins)

    started_at = time.monotonic()
    response = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    elapsed = time.monotonic() - started_at

    assert response.status_code == 202, response.text
    assert elapsed < 2.0, f"start held the client for {elapsed:.2f}s"
    payload = response.json()
    assert payload["status"] == "starting"
    assert payload["run_id"] is None
    assert payload["job"]["status"] == "queued"
    assert payload["job"]["phase"] == "queued"
    assert payload["progress"]["phase"] == "queued"
    assert payload["progress"]["job_status"] == "queued"

    # The job poll endpoint is the lightweight reload/resume target.
    polled = api_client.get(f"/api/v1/setup/sessions/{session['session_id']}/job")
    assert polled.status_code == 200
    assert polled.json()["job"]["job_id"] == payload["job"]["job_id"]

    context.worker.drain(timeout_s=90)
    final = _session(api_client, session["session_id"])
    assert final["status"] == "started", final["error"]
    assert final["run_id"]
    assert final["job"]["status"] == "succeeded"
    phases = [item["phase"] for item in final["job"]["phases"]]
    assert phases[0] == "resolving"
    assert phases[-1] == "queued"
    assert final["progress"]["run_status"] == RunStatus.COMPLETED.value


def test_phase_progression_is_observed_from_server_truth(
    api_client, context, builtins, monkeypatch
):
    real_resolve = context.onboarding.resolve_source
    real_scan = context.onboarding.start_scan

    def slow_resolve(**kwargs):
        on_phase = kwargs.get("on_phase")
        if on_phase:
            on_phase("resolving", "slow fake resolution")
        time.sleep(0.35)
        source = real_resolve(**kwargs)
        if on_phase:
            on_phase("cloning", "slow fake clone")
        time.sleep(0.35)
        return source

    def slow_scan(**kwargs):
        time.sleep(0.35)
        return real_scan(**kwargs)

    monkeypatch.setattr(context.onboarding, "resolve_source", slow_resolve)
    monkeypatch.setattr(context.onboarding, "start_scan", slow_scan)

    session = _create(api_client, builtins)
    response = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert response.status_code == 202

    # ``queued`` is the transient phase between the 202 and the worker's first
    # ``advance``. A poller can lose the race on a loaded host: the drain reaches
    # ``resolving`` before the first sample, so the sampled set never contains
    # ``queued``. Seed the observation from the server truth that already exists
    # in the start response, and assert it, so the test still fails if setup
    # never reports the queue phase at all.
    started = response.json()
    assert started["progress"]["phase"] == "queued", started["progress"]
    seen_phases: list[str] = [started["progress"]["phase"]]

    thread = _drain_in_background(context)
    try:
        def progressed():
            current = _session(api_client, session["session_id"])
            # Sample the durable phase history, not only the instantaneous
            # ``progress.phase``. The instantaneous field only shows the phase
            # that is current at sample time, so a starved poll can step over a
            # transient one (``resolving`` is current for 0.35 s here). The
            # history is append-only server truth, so any later sample --
            # including the terminal one that ends this loop -- still reports
            # every phase the worker recorded. Coverage therefore does not
            # depend on poll scheduling.
            history = [
                item["phase"] for item in (current.get("job") or {}).get("phases") or []
            ]
            for phase in [current["progress"]["phase"], *history]:
                if phase not in seen_phases:
                    seen_phases.append(phase)
            if current["status"] in {"started", "failed", "cancelled"}:
                return current
            return None

        final = _wait_for(progressed, timeout=60)
    finally:
        thread.join(timeout=30)
    assert not thread.is_alive(), "the worker drain did not finish"

    assert final["status"] == "started", final["error"]
    assert {"queued", "resolving", "gates"} <= set(seen_phases), seen_phases
    committed = [item["phase"] for item in final["job"]["phases"]]
    ordered = ["resolving", "cloning", "gates", "freeze", "plan", "queued"]
    indexes = [ordered.index(phase) for phase in committed if phase in ordered]
    assert indexes == sorted(indexes), committed
    assert {"resolving", "cloning", "gates", "freeze", "plan", "queued"} <= set(committed)
    for item in final["job"]["phases"]:
        assert item["at"] > 0
        assert item["detail"]


def test_slow_onboarding_over_five_minutes_never_blocks_start(
    api_client, context, builtins, monkeypatch
):
    """The fake step has no upper bound; holding it is the >5-minute scenario.

    CI does not sleep for five minutes: the assertion is that the start request
    returns while onboarding is still blocked in a step whose duration is
    arbitrary. The client therefore cannot time out waiting for setup.
    """
    entered, release = _block_gates(monkeypatch, context)
    session = _create(api_client, builtins)

    started_at = time.monotonic()
    response = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    elapsed = time.monotonic() - started_at
    assert response.status_code == 202
    assert elapsed < 2.0, f"start waited {elapsed:.2f}s for a blocked onboarding step"

    thread = _drain_in_background(context)
    assert entered.wait(timeout=20)
    _wait_for(
        lambda: _session(api_client, session["session_id"])["progress"]["phase"] == "gates",
        timeout=20,
    )
    blocked = _session(api_client, session["session_id"])
    assert blocked["status"] == "starting"
    assert blocked["run_id"] is None
    assert blocked["job"]["status"] == "running"
    assert blocked["job"]["attempt"] == 1
    assert blocked["progress"]["message"]

    # A reload re-reads the same server truth; no client state is required.
    reloaded = api_client.get(f"/api/v1/setup/sessions/{session['session_id']}").json()
    assert reloaded["job"]["job_id"] == blocked["job"]["job_id"]
    assert reloaded["progress"]["phase"] == "gates"

    release.set()
    thread.join(timeout=90)
    assert not thread.is_alive()
    final = _session(api_client, session["session_id"])
    assert final["status"] == "started", final["error"]
    assert final["run_id"]


def test_duplicate_start_is_idempotent_while_running(
    api_client, context, builtins, monkeypatch
):
    entered, release = _block_gates(monkeypatch, context)
    session = _create(api_client, builtins)
    first = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert first.status_code == 202
    job_id = first.json()["job"]["job_id"]

    thread = _drain_in_background(context)
    assert entered.wait(timeout=20)
    second = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert second.status_code == 202
    assert second.json()["job"]["job_id"] == job_id
    assert len(context.store.list_setup_jobs(session_id=session["session_id"])) == 1

    release.set()
    thread.join(timeout=90)
    assert not thread.is_alive()
    final = _session(api_client, session["session_id"])
    assert final["status"] == "started"
    assert final["job"]["job_id"] == job_id
    assert len(context.store.list_setup_jobs(session_id=session["session_id"])) == 1

    # Starting an already-started session is a no-op that returns the run.
    again = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert again.status_code == 202
    assert again.json()["run_id"] == final["run_id"]
    assert len(context.store.list_setup_jobs(session_id=session["session_id"])) == 1

    runs = [
        run
        for run in context.store.list_runs(project_id=context.project.project_id, limit=1000)
        if (run.spec.metadata or {}).get("setup_session_id") == session["session_id"]
    ]
    assert len(runs) == 1


def test_cancel_queued_job_is_immediate(api_client, context, builtins):
    session = _create(api_client, builtins)
    started = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert started.status_code == 202

    cancelled = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:cancel",
        json={"reason": "changed my mind"},
    )
    assert cancelled.status_code == 200, cancelled.text
    payload = cancelled.json()
    assert payload["status"] == "cancelled"
    assert payload["run_id"] is None
    assert payload["job"]["status"] == "cancelled"
    assert payload["job"]["phase"] == "cancelled"
    assert payload["progress"]["phase"] == "cancelled"
    assert payload["error"]["detail"] == "changed my mind"

    context.worker.drain(timeout_s=10)
    assert _session(api_client, session["session_id"])["run_id"] is None
    assert not [
        run
        for run in context.store.list_runs(project_id=context.project.project_id, limit=1000)
        if (run.spec.metadata or {}).get("setup_session_id") == session["session_id"]
    ]


def test_cancel_running_job_stops_at_phase_boundary(
    api_client, context, builtins, monkeypatch
):
    entered, release = _block_gates(monkeypatch, context)
    session = _create(api_client, builtins)
    started = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert started.status_code == 202

    context.worker.tick()  # claim and start the job in this process
    assert entered.wait(timeout=20)
    _wait_for(
        lambda: _session(api_client, session["session_id"])["job"]["status"] == "running",
        timeout=20,
    )

    cancelled = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:cancel",
        json={"reason": "operator cancelled"},
    )
    assert cancelled.status_code == 200
    mid = cancelled.json()
    # A running job cannot be interrupted inside a blocking clone/gate call, so
    # cancel is a request until the next boundary. The API says so honestly.
    assert mid["status"] == "starting"
    assert mid["job"]["cancel_requested"] is True
    assert mid["progress"]["cancel_requested"] is True

    release.set()
    context.worker.drain(timeout_s=90)
    final = _session(api_client, session["session_id"])
    assert final["status"] == "cancelled"
    assert final["run_id"] is None
    assert final["job"]["status"] == "cancelled"
    assert final["error"]["code"] == "SETUP_CANCELLED"
    assert "cancelled" in [item["phase"] for item in final["job"]["phases"]]


def test_worker_restart_requeues_a_claimed_job(api_client, context, builtins):
    """A durable job survives an API/worker restart instead of being lost."""
    session = _create(api_client, builtins)
    started = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert started.status_code == 202
    job_id = started.json()["job"]["job_id"]

    # Simulate a worker process that claimed the job and then died: the lease
    # is already expired and no phases were committed.
    claimed = context.store.claim_next_setup_job(holder_id="dead-worker", ttl_s=-1)
    assert claimed["job_id"] == job_id
    assert claimed["status"] == "running"
    assert _session(api_client, session["session_id"])["status"] == "starting"

    recovered = context.worker.recover(fresh_process=True)
    assert any(item["job_id"] == job_id for item in recovered["setup_jobs"])
    requeued = context.store.get_setup_job(job_id)
    assert requeued["status"] == "queued"
    assert requeued["attempt"] == 1
    assert requeued["holder_id"] == ""
    assert _session(api_client, session["session_id"])["status"] == "starting"

    # The next worker start picks the same durable job up and finishes it.
    context.worker.drain(timeout_s=90)
    final = _session(api_client, session["session_id"])
    assert final["status"] == "started", final["error"]
    assert final["job"]["job_id"] == job_id
    assert final["job"]["status"] == "succeeded"
    assert final["job"]["attempt"] == 2


def test_terminal_failure_never_pushes_session_updated_at_backwards(
    api_client, context, builtins, monkeypatch
):
    """The worker's terminal-status write must not regress the audit clock."""
    session = _create(api_client, builtins)
    started = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:start", json={}
    )
    assert started.status_code == 202, started.text
    claimed = context.store.claim_next_setup_job(
        holder_id=context.worker.holder_id, ttl_s=60
    )
    assert claimed["job_id"] == started.json()["job"]["job_id"]

    record = context.store.get_setup_session(session["session_id"])
    future = float(record["updated_at"]) + 3600.0
    record["updated_at"] = future
    context.store.save_setup_session(record)

    def boom(job_id: str) -> None:
        raise RuntimeError("forced setup failure")

    monkeypatch.setattr(context.worker, "setup_runner", boom)
    context.worker._run_setup_job(claimed)

    after = context.store.get_setup_session(session["session_id"])
    assert after["status"] == "failed"
    assert after["updated_at"] >= future


def test_lost_job_fails_with_attempt_budget_detail(api_client, context, builtins):
    session = _create(api_client, builtins)
    started = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    job_id = started.json()["job"]["job_id"]

    for _ in range(2):
        claimed = context.store.claim_next_setup_job(holder_id="dead-worker", ttl_s=-1)
        assert claimed["job_id"] == job_id
        context.worker._recovered = False
        context.worker.recover(fresh_process=True)

    failed = _session(api_client, session["session_id"])
    assert failed["status"] == "failed"
    assert failed["run_id"] is None
    assert failed["error"]["code"] == "SETUP_JOB_LOST"
    assert "retry budget" in failed["error"]["detail"]
    assert failed["job"]["status"] == "failed"
    assert failed["job"]["attempt"] == 2
    assert failed["progress"]["phase"] == "failed"


def test_retry_failed_start_uses_saved_inputs(api_client, context, builtins, monkeypatch):
    real_resolve = context.onboarding.resolve_source
    calls = {"resolve": 0}

    def flaky_resolve(**kwargs):
        calls["resolve"] += 1
        if calls["resolve"] == 1:
            raise ValidationError(
                "fake clone failed: unreachable repository",
                fields={"repo_url": "unreachable"},
            )
        return real_resolve(**kwargs)

    monkeypatch.setattr(context.onboarding, "resolve_source", flaky_resolve)
    session = _create(api_client, builtins)
    started = api_client.post(f"/api/v1/setup/sessions/{session['session_id']}:start", json={})
    assert started.status_code == 202
    first_job = started.json()["job"]["job_id"]

    context.worker.drain(timeout_s=30)
    failed = _session(api_client, session["session_id"])
    assert failed["status"] == "failed"
    assert failed["run_id"] is None
    assert failed["error"]["code"] == "VALIDATION_FAILED"
    assert "fake clone failed" in failed["error"]["detail"]
    assert failed["error"]["fields"]["repo_url"] == "unreachable"
    assert failed["job"]["status"] == "failed"
    assert failed["job"]["error"]["fields"]["repo_url"] == "unreachable"
    assert failed["progress"]["phase"] == "failed"
    assert failed["progress"]["message"]

    retried = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:retry", json={}
    )
    assert retried.status_code == 202
    retried_payload = retried.json()
    assert retried_payload["status"] == "starting"
    assert retried_payload["job"]["job_id"] != first_job
    assert retried_payload["job"]["status"] == "queued"

    context.worker.drain(timeout_s=90)
    final = _session(api_client, session["session_id"])
    assert final["status"] == "started", final["error"]
    assert final["run_id"]
    jobs = context.store.list_setup_jobs(session_id=session["session_id"])
    assert len(jobs) == 2
    assert {job["status"] for job in jobs} == {"failed", "succeeded"}

    # Retry on a started session is idempotent, not a second run.
    again = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:retry", json={}
    )
    assert again.status_code == 202
    assert again.json()["run_id"] == final["run_id"]
    assert len(context.store.list_setup_jobs(session_id=session["session_id"])) == 2
