from __future__ import annotations

import json
from dataclasses import replace

from benchy.states import ManifestStatus, RunStatus


def test_handoff_problem_json_carries_verdict(api_client, git_repo):
    repo = git_repo(
        "api-blocked-repo",
        {
            "README.md": "# mytool\n\nA small CLI.\n",
            # The declared bin target is checked in: a missing one is refused at
            # scan time now, and this fixture exists to reach the gates.
            "cli.js": "console.log('mytool');\n",
            "package.json": '{"name": "mytool", "version": "1.2.3", "bin": {"mytool": "cli.js"}}',
        },
    )
    response = api_client.post(
        "/api/v1/handoff/evaluate", json={"repo_url": str(repo), "wait": False}
    )
    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["code"] == "HANDOFF_BLOCKED"
    verdict = body["verdict"]
    assert verdict["status"] == "BLOCKED"
    assert isinstance(verdict["failing_gates"], list)
    assert verdict["failing_gates"]
    # A plain conflict (no verdict) must not grow a "verdict" key.
    missing = api_client.get("/api/v1/runs/run_missing")
    assert "verdict" not in missing.json()


def test_harness_list_serves_attempt_summaries_and_show_keeps_the_reports(
    api_client, context, frozen_harness
):
    """The list projection must not carry the report body of every attempt.

    `GET /harnesses` is the list route, so an append-only attempt log that
    embedded each `report` made one harness's list row grow without bound
    (qa measured 45,643 bytes for 22 attempts). The summaries keep the list
    flat; `harness show` and `/harnesses/{id}/gates` still carry the reports.
    """
    prior = frozen_harness.gate_report or {}
    attempted_at = float(prior.get("created_at") or 0.0) + 60.0
    padding = "PADDING-" + ("x" * 4_000)
    report = {
        **prior,
        "verdict": "fail",
        "created_at": attempted_at,
        "checks": [
            {**check, "status": "fail", "detail": f"install failed: exit 137: {padding}"}
            if check.get("id") == "install"
            else check
            for check in prior.get("checks", [])
        ],
    }
    context.store.save_harness(
        replace(frozen_harness, status=ManifestStatus.REJECTED, gate_report=report)
    )
    manifest_id = frozen_harness.manifest_id

    listed = api_client.get("/api/v1/harnesses").json()["items"]
    (item,) = listed
    assert [a["verdict"] for a in item["gate_attempts"]] == ["pass", "fail"]
    for attempt in item["gate_attempts"]:
        assert set(attempt) == {
            "attempt_id",
            "status",
            "verdict",
            "failure_class",
            "attempted_at",
        }
    assert item["gate_attempts"][-1]["failure_class"] == "infra"
    # The report body is not in the list payload at all -- not just unnamed.
    assert padding not in api_client.get("/api/v1/harnesses").text

    show_path = f"/api/v1/harnesses/{manifest_id}"
    shown = api_client.get(show_path).json()
    assert [a["failure_class"] for a in shown["gate_attempts"]] == ["", "infra"]
    assert shown["gate_attempts"][-1]["report"]["created_at"] == attempted_at
    assert padding in api_client.get(show_path).text

    gates_path = f"{show_path}/gates"
    gates = api_client.get(gates_path).json()
    assert gates["attempts"][-1]["report"]["verdict"] == "fail"
    assert padding in api_client.get(gates_path).text


def test_health_and_catalog(api_client):
    health = api_client.get("/api/v1/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"
    assert health.json()["product"] == "benchy"
    # Build identity is additive: /health names the code this process imported,
    # plus the process itself (pid/imported_at/version), so two servers on one
    # home are distinguishable (t_84f3c7ef).
    assert set(health.json()["build"]) == {
        "commit",
        "dirty",
        "behind_origin_master",
        "checkout",
        "source",
        "version",
        "pid",
        "imported_at",
    }
    models = api_client.get("/api/v1/models").json()["items"]
    assert any(m["model_id"] == "fixture-model" and m["price_known"] for m in models)
    assert any(m["model_id"] == "mystery-model" and not m["price_known"] for m in models)
    benchmarks = api_client.get("/api/v1/benchmarks").json()["items"]
    names = {item["benchmark"]["name"] for item in benchmarks}
    assert {"terminal-bench-lite", "swe-lite"} <= names
    # OpenAPI is generated from the routes and validates as a document.
    schema = api_client.get("/openapi.json").json()
    assert schema["openapi"].startswith("3.")
    assert "/api/v1/runs" in schema["paths"]


def test_problem_json_and_static_web(api_client):
    missing = api_client.get("/api/v1/runs/run_missing")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("application/problem+json")
    payload = missing.json()
    assert payload["code"] == "NOT_FOUND"
    assert payload["type"].startswith("https://benchy.dev/errors/")
    index = api_client.get("/")
    assert index.status_code == 200
    assert "benchy" in index.text.lower()
    assert api_client.get("/assets/app.js").status_code == 200
    assert api_client.get("/assets/styles.css").status_code == 200
    assert api_client.get("/app/runs/example").status_code == 200


def test_source_scan_freeze_flow(api_client):
    source = api_client.post(
        "/api/v1/sources", json={"repo_url": "fixture://demo-harness"}
    )
    assert source.status_code == 201, source.text
    source_data = source.json()
    assert len(source_data["commit"]) == 40
    scan = api_client.post(
        "/api/v1/harnesses:scan", json={"source_id": source_data["source_id"]}
    )
    assert scan.status_code == 201, scan.text
    scan_data = scan.json()
    assert scan_data["gates_passed"] is True
    harness = api_client.get(f"/api/v1/harnesses/{scan_data['harness_id']}")
    assert harness.status_code == 200
    assert harness.json()["status"] in {"gated", "frozen"}
    if harness.json()["status"] == "gated":
        frozen = api_client.post(
            f"/api/v1/harnesses/{scan_data['harness_id']}:freeze",
            json={"reason": "test"},
            headers={"Idempotency-Key": "freeze-test"},
        )
        assert frozen.status_code == 200, frozen.text
        assert frozen.json()["status"] == "frozen"
    agents = api_client.get("/api/v1/agents/runs").json()["items"]
    assert any(a["agent_run_id"] == scan_data["agent_run_id"] for a in agents)
    trace = api_client.get(f"/api/v1/agents/runs/{scan_data['agent_run_id']}").json()
    assert trace["steps"]
    assert trace["proposal"]["payload"]["manifest"]["name"] == "demo-harness"


def _create_run(api_client, frozen_harness, builtins, *, models=None, tasks=None, key=""):
    bmv = builtins["terminal_bench"]
    body = {
        "harness_manifest_id": frozen_harness.manifest_id,
        "benchmark_version_id": bmv.benchmark_version_id,
        "arms": [
            {
                "benchmark_version_id": bmv.benchmark_version_id,
                "model_ids": models or ["fixture-model"],
            }
        ],
        "task_ids": tasks or ["write-greeting"],
        "trials_per_task": 1,
        "budget": {"max_usd": 5.0, "max_prompt_tokens": 500_000},
        "concurrency": {"max_trials": 1, "max_per_node": 1},
        "verification": {"repeats": 2},
    }
    headers = {"Idempotency-Key": key} if key else {}
    return api_client.post("/api/v1/runs", json=body, headers=headers)


def test_run_lifecycle_report_evidence_and_sse(api_client, context, frozen_harness, builtins):
    created = _create_run(api_client, frozen_harness, builtins, tasks=["write-greeting", "add-two-numbers"])
    assert created.status_code == 201, created.text
    run = created.json()
    planned = api_client.post(f"/api/v1/runs/{run['run_id']}:plan", json={})
    assert planned.status_code == 200, planned.text
    assert planned.json()["plan"]["budget_ok"] is True
    started = api_client.post(
        f"/api/v1/runs/{run['run_id']}:start", json={"reason": "test"}
    )
    assert started.status_code == 200, started.text
    assert started.json()["status"] == "QUEUED"
    context.worker.drain(timeout_s=40)
    final = api_client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert final["status"] == "COMPLETED"
    assert final["totals"]["passed"] == 2
    assert final["totals"]["scored"] == 2
    trials = api_client.get(f"/api/v1/runs/{run['run_id']}/trials").json()["items"]
    assert len(trials) == 2
    assert all(len(t["verification"]["repeats"]) == 2 for t in trials)
    report = api_client.get(f"/api/v1/runs/{run['run_id']}/report?format=json")
    assert report.status_code == 200
    assert report.json()["denominator"]["scored"] == 2
    md = api_client.get(f"/api/v1/runs/{run['run_id']}/report?format=md")
    assert "denominator integrity" in md.text.lower()
    html = api_client.get(f"/api/v1/runs/{run['run_id']}/report?format=html")
    assert html.status_code == 200 and "<html" in html.text.lower()
    evidence = api_client.get(f"/api/v1/runs/{run['run_id']}/evidence").json()
    assert evidence["artifacts"]
    assert evidence["bundle"]["verified"] is True
    sha = evidence["artifacts"][0]["sha256"]
    blob = api_client.get(f"/api/v1/runs/{run['run_id']}/evidence/{sha}")
    assert blob.status_code == 200 and len(blob.content) > 0
    verify = api_client.post(f"/api/v1/runs/{run['run_id']}:verify", json={})
    assert verify.status_code == 200
    assert verify.json()["ok"] is True

    # SSE replays the event store and terminates after the run is terminal.
    lines = []
    with api_client.stream("GET", f"/api/v1/runs/{run['run_id']}/stream?after=0") as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        for line in response.iter_lines():
            lines.append(line)
            if line.startswith("event: stream.end"):
                break
            if len(lines) > 5000:
                break
    assert any(line.startswith("event: trial.result") for line in lines)
    assert any(line.startswith("event: run.finished") for line in lines)


def test_idempotency_and_conflict(api_client, frozen_harness, builtins):
    first = _create_run(api_client, frozen_harness, builtins, key="idem-1")
    second = _create_run(api_client, frozen_harness, builtins, key="idem-1")
    assert first.status_code == second.status_code == 201
    assert first.json()["run_id"] == second.json()["run_id"]
    bmv = builtins["terminal_bench"]
    different = {
        "harness_manifest_id": frozen_harness.manifest_id,
        "benchmark_version_id": bmv.benchmark_version_id,
        "arms": [{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["mystery-model"]}],
        "task_ids": ["write-greeting"],
    }
    conflict = api_client.post("/api/v1/runs", json=different, headers={"Idempotency-Key": "idem-1"})
    assert conflict.status_code == 409
    assert conflict.json()["code"] == "CONFLICT"


def test_pause_resume_cancel_and_actions(api_client, context, frozen_harness, builtins):
    run = _create_run(api_client, frozen_harness, builtins, tasks=["add-two-numbers"]).json()
    api_client.post(f"/api/v1/runs/{run['run_id']}:plan", json={})
    api_client.post(f"/api/v1/runs/{run['run_id']}:start", json={"reason": "test"})
    paused = api_client.post(
        f"/api/v1/runs/{run['run_id']}:pause", json={"reason": "break"}
    )
    assert paused.status_code == 200
    assert paused.json()["status"] == "PAUSED"
    assert api_client.post(
        f"/api/v1/runs/{run['run_id']}:pause", json={"reason": "again"}
    ).json()["status"] == "PAUSED"
    resumed = api_client.post(
        f"/api/v1/runs/{run['run_id']}:resume", json={"reason": "continue"}
    )
    assert resumed.json()["status"] == "QUEUED"
    context.worker.drain(timeout_s=30)
    completed = api_client.get(f"/api/v1/runs/{run['run_id']}").json()
    assert completed["status"] == "COMPLETED"
    # Generic action endpoint: pause is refused on a completed run? It is a
    # terminal state, so a cancel is refused.
    refused = api_client.post(
        f"/api/v1/runs/{run['run_id']}:cancel", json={"reason": "too late"}
    )
    assert refused.status_code == 409
    # Quarantine is recorded even after completion.
    q = api_client.post(
        f"/api/v1/runs/{run['run_id']}/actions",
        json={"type": "QUARANTINE_TASK", "task_id": "add-two-numbers", "reason": "fixture"},
    )
    assert q.status_code == 200
    assert "add-two-numbers" in api_client.get(f"/api/v1/runs/{run['run_id']}").json()["recovery"]["quarantined_tasks"]


def test_list_pagination_and_events(api_client, context, frozen_harness, builtins):
    for i in range(3):
        _create_run(api_client, frozen_harness, builtins, tasks=["write-greeting"], key=f"page-{i}")
    page = api_client.get("/api/v1/runs?limit=2").json()
    assert len(page["items"]) == 2
    assert page["next_cursor"]
    run_id = page["items"][0]["run_id"]
    events = api_client.get(f"/api/v1/runs/{run_id}/events?limit=5").json()
    assert "items" in events and "last_seq" in events
    assert api_client.get("/api/v1/runs?status=BOGUS").json()["items"] == []


def test_rerun_verifier_on_stored_artifacts_does_not_change_the_score(api_client, context, frozen_harness, builtins):
    run = _create_run(api_client, frozen_harness, builtins, tasks=["write-greeting"]).json()
    api_client.post(f"/api/v1/runs/{run['run_id']}:plan", json={})
    api_client.post(f"/api/v1/runs/{run['run_id']}:start", json={})
    context.worker.drain(timeout_s=30)
    trial = api_client.get(f"/api/v1/runs/{run['run_id']}/trials").json()["items"][0]
    before = api_client.get(f"/api/v1/runs/{run['run_id']}/report?format=json").json()
    rerun = api_client.post(
        f"/api/v1/runs/{run['run_id']}/trials/{trial['trial_id']}:verify",
        json={"repeats": 2},
    )
    assert rerun.status_code == 200, rerun.text
    payload = rerun.json()
    assert payload["confidence"] == "2/2 PASS"
    assert payload["evidence"]
    after = api_client.get(f"/api/v1/runs/{run['run_id']}/report?format=json").json()
    assert before["denominator"] == after["denominator"]
