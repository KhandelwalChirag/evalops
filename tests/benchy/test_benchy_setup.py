"""Guided setup API: options, validation, secrets, subset, start, idempotency.

All tests use the fixture repository, built-in benchmarks, and the fake model
provider. Nothing here clones from the network or calls a real model.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess

from benchy.states import RunStatus


def _body(builtins, **overrides):
    bmv = builtins["terminal_bench"]
    body = {
        "repo_url": "fixture://demo-harness",
        "benchmark_version_ids": [bmv.benchmark_version_id],
        "scope": "full",
        "model_ref": "fixture-model",
        "assistant_harness": "builtin",
        "trials_per_task": 1,
        "verification_repeats": 2,
        "max_usd": 5.0,
        "max_wall_clock_s": 600,
    }
    body.update(overrides)
    return body


def _assert_validation(response, field):
    assert response.status_code == 422, response.text
    payload = response.json()
    assert payload["code"] == "VALIDATION_FAILED"
    assert field in payload["fields"] or field in payload["detail"], payload


def test_setup_options_shape(api_client, builtins, monkeypatch):
    response = api_client.get("/api/v1/setup/options")
    assert response.status_code == 200, response.text
    data = response.json()

    harnesses = {item["id"]: item for item in data["assistant_harnesses"]}
    assert {"claude-code", "codex", "opencode", "builtin"} <= set(harnesses)
    assert harnesses["builtin"]["installed"] is True
    assert harnesses["builtin"]["builtin"] is True
    for item in harnesses.values():
        assert isinstance(item["installed"], bool)

    providers = {item["id"]: item for item in data["providers"]}
    assert {"nvidia-nim", "openrouter", "openai-compatible"} <= set(providers)
    for provider in providers.values():
        assert isinstance(provider["api_key_present"], bool)
        assert isinstance(provider["configured"], bool)
    assert set(data["provider_keys"]) >= {"nvidia-nim", "openrouter", "openai-compatible"}

    bmv = builtins["terminal_bench"]
    version = next(
        item
        for item in data["benchmark_versions"]
        if item["benchmark_version_id"] == bmv.benchmark_version_id
    )
    assert version["task_count"] == len(bmv.tasks)
    assert version["task_ids"] == bmv.task_ids
    assert version["verifier_mode"] == "artifact"
    assert version["health"] in {"healthy", "broken", "unknown"}

    capacity = data["capacity"]
    assert capacity["cpus"] > 0
    assert capacity["memory_mb"] > 0
    assert isinstance(capacity["docker_reachable"], bool)
    assert isinstance(capacity["suggested_concurrency"], int)
    assert capacity["suggested_concurrency"] >= 1

    fixture_model = next(item for item in data["models"] if item["model_id"] == "fixture-model")
    assert fixture_model["ref"].endswith("::fixture-model")
    assert "api_key_ref" not in fixture_model
    assert '"api_key":' not in json.dumps(data)
    assert "secret-file://" not in json.dumps(data)

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-only-value")
    refreshed = api_client.get("/api/v1/setup/options").json()
    refreshed_providers = {item["id"]: item for item in refreshed["providers"]}
    assert refreshed_providers["openrouter"]["api_key_present"] is True
    assert refreshed_providers["openrouter"]["key_present"] is True
    assert refreshed["provider_keys"]["openrouter"] is True
    assert "test-only-value" not in json.dumps(refreshed)


def test_setup_session_validation(api_client, builtins):
    bmv = builtins["terminal_bench"]
    _assert_validation(
        api_client.post("/api/v1/setup/sessions", json=_body(builtins, benchmark_version_ids=[])),
        "benchmark_version_ids",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(builtins, benchmark_version_ids=["bmkv_does_not_exist"]),
        ),
        "benchmark_version_ids",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions", json=_body(builtins, scope="subset")
        ),
        "task_ids",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(builtins, scope="subset", task_ids=["not-a-task"]),
        ),
        "task_ids",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(builtins, task_ids=["write-greeting"]),
        ),
        "task_ids",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions", json=_body(builtins, model_ref="missing-model")
        ),
        "model_ref",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(
                builtins,
                model_ref="missing-model",
                provider="not-a-provider",
                base_url="https://example.invalid/v1",
            ),
        ),
        "provider",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(
                builtins,
                model_ref="missing-model",
                provider="openai-compatible",
                base_url="https://example.invalid/v1",
                api_key_env="not a name",
            ),
        ),
        "api_key_env",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(builtins, assistant_harness="not-a-harness"),
        ),
        "assistant_harness",
    )
    _assert_validation(
        api_client.post(
            "/api/v1/setup/sessions",
            json=_body(builtins, repo_url="http://example.com/repo.git"),
        ),
        "repo_url",
    )


def test_setup_unavailable_cli_is_honest_and_falls_back(api_client, builtins, monkeypatch):
    monkeypatch.setattr("benchy.setup.shutil.which", lambda *args, **kwargs: None)
    options = api_client.get("/api/v1/setup/options").json()
    harnesses = {item["id"]: item for item in options["assistant_harnesses"]}
    assert harnesses["builtin"]["available"] is True
    assert harnesses["builtin"]["status"] == "builtin"
    for harness_id in ("claude-code", "codex", "opencode"):
        item = harnesses[harness_id]
        assert item["installed"] is False
        assert item["available"] is False
        assert item["status"] == "unavailable"
        assert item["fallback"] == "deterministic scanner"
        assert "not installed" in item["unavailable_reason"]
        assert "no assistant command runs" in item["fallback_note"].lower()

    created = api_client.post(
        "/api/v1/setup/sessions",
        json=_body(builtins, assistant_harness="claude-code"),
    )
    assert created.status_code == 201, created.text
    session = created.json()
    availability = session["assistant_availability"]
    assert availability["available"] is False
    assert availability["status"] == "unavailable"
    assert availability["fallback"] == "deterministic scanner"
    assert any("deterministic scanner" in warning for warning in session["warnings"])

    # A missing CLI never turns into a claimed capability or an empty success.
    assert session["assistant_harness"]["installed"] is False
    assert session["harness"] is None


def test_setup_api_key_is_never_returned(api_client, context, settings, builtins):
    secret = "sk-test-DO-NOT-LEAK-0123456789"
    body = _body(
        builtins,
        model_ref="wizard-model",
        provider="openai-compatible",
        base_url="https://example.invalid/v1",
        api_key=secret,
    )
    created = api_client.post("/api/v1/setup/sessions", json=body)
    assert created.status_code == 201, created.text
    assert secret not in created.text
    session = created.json()
    session_id = session["session_id"]
    assert session["model"]["key_present"] is True
    assert session["model"]["api_key_env"] == ""
    assert session["status"] == "draft"

    fetched = api_client.get(f"/api/v1/setup/sessions/{session_id}")
    assert fetched.status_code == 200
    assert secret not in fetched.text
    listed = api_client.get("/api/v1/setup/sessions")
    assert listed.status_code == 200
    assert secret not in listed.text

    # The raw value is not in the durable record either; only a file reference.
    record = context.store.get_setup_session(session_id)
    assert secret not in json.dumps(record)
    ref = record["selection"]["model"]["api_key_ref"]
    assert ref == f"secret-file://secrets/setup/{session_id}.key"
    assert settings.api_key_for(ref) == secret

    path = settings.home / "secrets" / "setup" / f"{session_id}.key"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8") == secret
    for endpoint in context.store.list_endpoints():
        assert secret not in json.dumps(endpoint.to_dict())

    # api_key_env wins over an inline key and does not create another file.
    os.environ["BENCHY_SETUP_TEST_KEY"] = "env-secret-value"
    try:
        env_body = _body(
            builtins,
            model_ref="env-model",
            provider="openai-compatible",
            base_url="https://example.invalid/v1",
            api_key="sk-inline-ignored",
            api_key_env="BENCHY_SETUP_TEST_KEY",
        )
        env_created = api_client.post("/api/v1/setup/sessions", json=env_body)
    finally:
        os.environ.pop("BENCHY_SETUP_TEST_KEY", None)
    assert env_created.status_code == 201, env_created.text
    env_session = env_created.json()
    env_record = context.store.get_setup_session(env_session["session_id"])
    assert env_record["selection"]["model"]["api_key_ref"] == "env://BENCHY_SETUP_TEST_KEY"
    assert env_session["model"]["key_present"] is True
    assert not (
        settings.home / "secrets" / "setup" / f"{env_session['session_id']}.key"
    ).exists()
    assert "sk-inline-ignored" not in env_created.text


def test_setup_subset_selection_and_list(api_client, builtins):
    bmv = builtins["terminal_bench"]
    selected = bmv.task_ids[0]
    body = _body(builtins, scope="subset", task_ids=[selected])
    created = api_client.post("/api/v1/setup/sessions", json=body)
    assert created.status_code == 201, created.text
    session = created.json()
    assert session["scope"] == "subset"
    assert session["requested_task_ids"] == [selected]
    assert [task["task_id"] for task in session["selected_tasks"]] == [selected]
    assert session["selected_tasks"][0]["benchmark_version_id"] == bmv.benchmark_version_id

    listed = api_client.get("/api/v1/setup/sessions")
    assert listed.status_code == 200
    ids = [item["session_id"] for item in listed.json()["items"]]
    assert session["session_id"] in ids


def test_setup_start_fixture_harness_and_builtin_benchmark(api_client, context, builtins):
    selected_versions = [
        builtins["terminal_bench"].benchmark_version_id,
        builtins["swe_lite"].benchmark_version_id,
    ]
    expected_tasks = len(builtins["terminal_bench"].tasks) + len(builtins["swe_lite"].tasks)
    created = api_client.post(
        "/api/v1/setup/sessions",
        json=_body(builtins, benchmark_version_ids=selected_versions),
    )
    assert created.status_code == 201, created.text
    session = created.json()
    assert session["run_id"] is None
    assert session["started"] is False
    assert session["benchmark_version_ids"] == selected_versions
    assert len(session["selected_tasks"]) == expected_tasks

    started = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:start",
        json={"reason": "setup test"},
    )
    assert started.status_code == 202, started.text
    payload = started.json()
    assert payload["status"] == "starting"
    assert payload["run_id"] is None
    assert payload["job"]["status"] in {"queued", "running"}
    assert payload["job"]["job_id"]
    context.worker.drain(timeout_s=90)
    refreshed = api_client.get(f"/api/v1/setup/sessions/{session['session_id']}")
    assert refreshed.status_code == 200
    payload = refreshed.json()
    run_id = payload["run_id"]
    assert run_id
    assert payload["dashboard_url"] == f"/#/runs/{run_id}"
    assert payload["linked"]["run_id"] == run_id
    assert payload["linked"]["source_id"]
    assert payload["linked"]["harness_manifest_id"]
    assert payload["linked"]["agent_run_id"]
    assert payload["source"]["commit"] and len(payload["source"]["commit"]) == 40
    assert payload["harness"]["status"] == "frozen"
    assert payload["harness"]["content_hash"]
    assert payload["gates"]["verdict"] == "pass"
    assert payload["status"] == "started"
    assert payload["job"]["status"] == "succeeded"
    assert [item["phase"] for item in payload["job"]["phases"]][-1] == "queued"

    current = refreshed.json()
    assert current["progress"]["run_status"] == RunStatus.COMPLETED.value
    assert current["progress"]["phase"] == "completed"
    assert current["progress"]["percent"] == 100
    assert current["progress"]["trials_total"] == expected_tasks
    assert current["progress"]["totals"]["passed"] == expected_tasks
    assert current["run"]["status"] == RunStatus.COMPLETED.value

    run = api_client.get(f"/api/v1/runs/{run_id}")
    assert run.status_code == 200
    assert run.json()["status"] == RunStatus.COMPLETED.value
    assert run.json()["spec"]["metadata"]["setup_session_id"] == session["session_id"]


def test_setup_auto_start(api_client, context, builtins):
    bmv = builtins["terminal_bench"]
    body = _body(
        builtins,
        scope="subset",
        task_ids=[bmv.task_ids[0]],
        auto_start=True,
    )
    response = api_client.post("/api/v1/setup/sessions", json=body)
    assert response.status_code == 201, response.text
    session = response.json()
    assert session["status"] == "starting"
    assert session["run_id"] is None
    assert session["job"]["status"] in {"queued", "running"}
    context.worker.drain(timeout_s=90)
    final = api_client.get(f"/api/v1/setup/sessions/{session['session_id']}").json()
    assert final["started"] is True
    assert final["run_id"]
    assert final["dashboard_url"] == f"/#/runs/{final['run_id']}"
    assert final["progress"]["run_status"] == RunStatus.COMPLETED.value
    assert final["progress"]["totals"]["passed"] == 1


def test_setup_create_and_start_are_idempotent(api_client, context, builtins):
    bmv = builtins["terminal_bench"]
    body = _body(builtins, scope="subset", task_ids=[bmv.task_ids[0]])
    first = api_client.post(
        "/api/v1/setup/sessions",
        json=body,
        headers={"Idempotency-Key": "setup-create-1"},
    )
    second = api_client.post(
        "/api/v1/setup/sessions",
        json=body,
        headers={"Idempotency-Key": "setup-create-1"},
    )
    assert first.status_code == second.status_code == 201
    first_session = first.json()
    assert second.json()["session_id"] == first_session["session_id"]

    session_id = first_session["session_id"]
    started = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:start",
        json={},
        headers={"Idempotency-Key": "setup-start-1"},
    )
    replayed = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:start",
        json={},
        headers={"Idempotency-Key": "setup-start-1"},
    )
    without_key = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:start", json={}
    )
    assert started.status_code == replayed.status_code == without_key.status_code == 202
    job_id = started.json()["job"]["job_id"]
    assert replayed.json()["job"]["job_id"] == job_id
    assert without_key.json()["job"]["job_id"] == job_id
    assert started.json()["run_id"] is None
    context.worker.drain(timeout_s=90)

    run_id = api_client.get(f"/api/v1/setup/sessions/{session_id}").json()["run_id"]
    assert run_id
    matching = [
        run
        for run in context.store.list_runs(
            project_id=context.project.project_id, limit=1000
        )
        if (run.spec.metadata or {}).get("setup_session_id") == session_id
    ]
    assert len(matching) == 1
    assert matching[0].run_id == run_id
    assert len(context.store.list_setup_jobs(session_id=session_id)) == 1


def test_setup_start_gate_failure_exposes_details(api_client, context, builtins, tmp_path):
    repo = tmp_path / "gui-repo"
    repo.mkdir()
    (repo / "README.md").write_text(
        "# cline\n\nA VS Code extension. No headless CLI.\n", encoding="utf-8"
    )
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)

    body = _body(builtins, repo_url=str(repo))
    created = api_client.post("/api/v1/setup/sessions", json=body)
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]

    failed = api_client.post(f"/api/v1/setup/sessions/{session_id}:start", json={})
    assert failed.status_code == 202, failed.text
    job_id = failed.json()["job"]["job_id"]
    context.worker.drain(timeout_s=90)

    current = api_client.get(f"/api/v1/setup/sessions/{session_id}").json()
    assert current["status"] == "failed"
    assert current["run_id"] is None
    assert current["job"]["job_id"] == job_id
    assert current["job"]["status"] == "failed"
    assert current["error"]["detail"]
    assert current["error"]["fields"]
    assert "harness" in current["error"]["detail"].lower() or "headless" in current["error"]["detail"].lower()
    assert current["linked"]["harness_manifest_id"]
    assert current["harness"]["status"] in {"unsupported", "rejected"}
    assert current["gates"] is None or current["gates"]["verdict"] != "pass"
