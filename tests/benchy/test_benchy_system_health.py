"""T6 system observation: health, issues, capacity, and secret hygiene.

Every test injects probes or uses the simulated runtime, so no live Docker
daemon is required. The API tests reuse the shared ``context`` fixture.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from benchy.api import create_app
from benchy.domain import Action, ModelEndpoint
from benchy.states import ActionStatus, ActionType, FailureClass
from benchy.system_health import SystemHealthService, recommend_concurrency


def _host(**overrides):
    data = {
        "cpu": {
            "count": 8,
            "load_1m": 0.4,
            "load_5m": 0.3,
            "load_15m": 0.2,
            "load_per_cpu": 0.05,
        },
        "memory": {"total_mb": 16384, "available_mb": 8192, "used_pct": 50.0},
        "disk": {"path": "/tmp", "total_mb": 100000, "free_mb": 50000, "used_pct": 50.0},
        "source": {"cpu": "fake", "load": "fake", "memory": "fake", "disk": "fake"},
    }
    data.update(overrides)
    return data


def _docker(**overrides):
    data = {
        "cli_present": True,
        "reachable": True,
        "server_version": "29.7.2",
        "running": 2,
        "benchy_running": 1,
        "containers": [
            {
                "id": "abc123",
                "name": "benchy-test",
                "image": "python:3.12-slim",
                "state": "running",
                "status": "Up",
                "labels": {"benchy.managed": "true", "benchy.run": "run_x"},
            }
        ],
        "truncated": False,
        "error": "",
    }
    data.update(overrides)
    return data


def _service(context, *, worker=None, runtime=None, host=None, docker=None,
             capacity=None, version="9.9.9") -> SystemHealthService:
    probes = {
        "version": lambda: version,
        "worker": lambda: worker
        or {
            "running": True,
            "holder_id": "worker_local_1",
            "node_id": "node_local_1",
            "executed": 3,
            "cycles": 10,
        },
        "runtime": lambda: runtime
        or {"driver": "process", "configured": "simulated", "isolated": False},
        "host": lambda: host or _host(),
        "docker": lambda: docker or _docker(),
        "capacity": lambda: capacity
        or {"cpus": 8.0, "memory_mb": 8192, "max_containers": 8},
        "now": lambda: 1_800_000_000.0,
    }
    return SystemHealthService(
        settings=context.settings,
        store=context.store,
        worker=context.worker,
        groups=context.groups,
        project_id=context.project.project_id,
        probes=probes,
    )


def _client(context, service: SystemHealthService):
    app = create_app(
        context.settings,
        context=context,
        start_worker=False,
        system_health_service=service,
    )
    return TestClient(app)


def test_health_shape_and_pass_status(context):
    service = _service(context)
    health = service.health()

    assert health["ok"] is True
    assert health["status"] == "pass"
    assert health["version"] == "9.9.9"
    assert health["project_id"]
    assert [check["id"] for check in health["checks"]] == [
        "api",
        "worker",
        "runtime",
        "docker",
        "host",
        "capacity",
        "models",
        "benchmarks",
        "runs",
    ]
    checks = {check["id"]: check for check in health["checks"]}
    assert all(check["status"] == "pass" for check in health["checks"])
    assert checks["worker"]["data"]["holder_id"] == "worker_local_1"
    assert checks["capacity"]["data"]["recommendation"]["concurrency"] >= 1
    assert health["summary"] == {"pass": 9, "warn": 0, "fail": 0}


def test_worker_and_required_docker_down_are_failures_and_issues(context):
    context.settings.runtime = "docker"
    service = _service(
        context,
        worker={
            "running": False,
            "holder_id": "worker_local_1",
            "node_id": "node_local_1",
            "executed": 0,
            "cycles": 0,
        },
        runtime={"driver": "docker", "configured": "docker", "isolated": True},
        docker=_docker(
            reachable=False,
            server_version="",
            running=0,
            benchy_running=0,
            containers=[],
            error="Docker daemon is not reachable",
        ),
    )

    health = service.health()
    checks = {check["id"]: check for check in health["checks"]}
    assert health["ok"] is False
    assert health["status"] == "fail"
    assert checks["worker"]["status"] == "fail"
    assert checks["docker"]["status"] == "fail"

    issues = service.issues()
    codes = {item["code"] for item in issues["items"]}
    assert {"WORKER_DOWN", "DOCKER_DOWN"} <= codes
    assert issues["counts"]["critical"] >= 2
    worker = next(item for item in issues["items"] if item["code"] == "WORKER_DOWN")
    assert worker["severity"] == "critical"
    assert worker["links"]["run"] is None


def test_issue_aggregation_links_guardian_exclusions_unknown_price_and_broken_tasks(
    context, run_factory, builtins
):
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=30)
    trial = context.store.list_trials(run.run_id)[0]
    trial.excluded = True
    trial.failure_class = FailureClass.VERIFIER_UNSTABLE
    trial.exclude_reason = "verifier repeats disagreed; excluded from the denominator"
    trial.verification = {"gateway": {"unknown_price_calls": 2, "price_known": False}}
    context.store.save_trial(trial)

    stored = context.store.get_run(run.run_id)
    recovery = dict(stored.recovery or {})
    recovery["guardian"] = [
        {
            "level": "warn",
            "code": "LATENCY_DRIFT",
            "detail": "max trial latency 40.0s exceeds 2x median 12.0s",
            "task_id": trial.task_id,
            "trial_id": trial.trial_id,
        }
    ]
    recovery["preflight_exclusions"] = [
        {
            "task_id": "write-greeting",
            "benchmark_version_id": builtins["terminal_bench"].benchmark_version_id,
            "reason": "task floor requires more CPU than this node has",
        }
    ]
    context.store.set_run_recovery(run.run_id, recovery)
    context.store.append_event(
        run.run_id,
        "health.gate",
        {
            "level": "warn",
            "code": "RETRY_RATE_SPIKE",
            "detail": "retries across the run exceeded the Tier B threshold",
        },
        trial_id=trial.trial_id,
    )

    action = Action.create(
        run_id=run.run_id,
        type=ActionType.ESCALATE,
        actor="rule",
        actor_id="guardian",
        reason="critical signal requires operator review",
        trial_id=trial.trial_id,
        task_id=trial.task_id,
    )
    action.status = ActionStatus.SUCCEEDED
    context.store.save_action(action)
    bmv = builtins["terminal_bench"]
    context.store.save_task_health(
        bmv.benchmark_version_id,
        "add-two-numbers",
        "broken",
        "gold solution failed the verifier",
        {"checks": {"gold_passes": {"status": "fail"}}},
    )

    issues = _service(context).issues()
    by_code = {}
    for item in issues["items"]:
        by_code.setdefault(item["code"], []).append(item)

    assert {
        "LATENCY_DRIFT",
        "EXCLUDED_TRIAL",
        "PREFLIGHT_EXCLUDED_TASK",
        "UNKNOWN_PRICE",
        "RETRY_RATE_SPIKE",
        "ESCALATION",
        "BROKEN_TASK",
    } <= set(by_code)
    assert by_code["LATENCY_DRIFT"][0]["run_id"] == run.run_id
    assert by_code["LATENCY_DRIFT"][0]["links"]["trial"].endswith(trial.trial_id)
    assert by_code["EXCLUDED_TRIAL"][0]["failure_class"] == "VERIFIER_UNSTABLE"
    assert by_code["EXCLUDED_TRIAL"][0]["links"]["run"].endswith(run.run_id)
    assert by_code["UNKNOWN_PRICE"][0]["links"]["trial"].endswith(trial.trial_id)
    escalation = by_code["ESCALATION"][0]
    assert escalation["severity"] == "critical"
    assert escalation["action_id"] == action.action_id
    assert escalation["links"]["action"]
    broken = by_code["BROKEN_TASK"][0]
    assert broken["task_id"] == "add-two-numbers"
    assert broken["links"]["benchmark_health"].endswith("/health")

    # Filtering and limiting operate on the same stable issue list.
    critical = _service(context).issues(severity="critical")
    assert critical["items"]
    assert all(item["severity"] == "critical" for item in critical["items"])
    with pytest.raises(ValueError):
        _service(context).issues(severity="bogus")

    with _client(context, _service(context)) as client:
        response = client.get(
            "/api/v1/system/issues",
            params={"severity": "warning", "limit": 1},
        )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["returned"] == 1
    assert page["truncated"] is True
    assert page["items"][0]["severity"] == "warning"


def test_capacity_recommendation_is_pure_explained_and_clamped():
    cpu = recommend_concurrency(
        cpu_available=8,
        memory_available_mb=4096,
        container_available=10,
        per_task_cpus=2,
        per_task_memory_mb=1024,
    )
    assert cpu.concurrency == 4
    assert cpu.capped_by == "cpu"
    assert "CPU" in cpu.reason and "memory" in cpu.reason

    memory = recommend_concurrency(
        cpu_available=6,
        memory_available_mb=2048,
        container_available=8,
        per_task_cpus=1,
        per_task_memory_mb=512,
    )
    assert memory.concurrency == 4
    assert memory.capped_by == "memory"

    requested = recommend_concurrency(
        cpu_available=8,
        memory_available_mb=8192,
        container_available=8,
        per_task_cpus=1,
        per_task_memory_mb=512,
        requested=2,
    )
    assert requested.concurrency == 2
    assert requested.capped_by == "requested"

    capped = recommend_concurrency(
        cpu_available=32,
        memory_available_mb=131072,
        container_available=32,
        per_task_cpus=1,
        per_task_memory_mb=512,
        safe_cap=8,
    )
    assert capped.concurrency == 8
    assert capped.capped_by == "safe_cap"

    empty = recommend_concurrency(
        cpu_available=1,
        memory_available_mb=256,
        container_available=1,
        per_task_cpus=1,
        per_task_memory_mb=512,
    )
    assert empty.concurrency == 0
    assert empty.capped_by == "insufficient_resources"
    assert "no concurrent trial fits" in empty.reason


def test_capacity_endpoint_uses_available_resources_and_reason(context):
    service = _service(context)
    with _client(context, service) as client:
        response = client.get(
            "/api/v1/system/capacity",
            params={
                "per_task_cpus": 2,
                "per_task_memory_mb": 1024,
                "requested": 3,
            },
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["capacity"]["total"] == {
        "cpus": 8.0,
        "memory_mb": 8192,
        "containers": 8,
    }
    assert payload["capacity"]["available"]["cpus"] == 8.0
    assert payload["active"]["docker_containers"] == 2
    assert payload["per_task"]["source"] == "query"
    assert payload["recommendation"]["concurrency"] == 3
    assert payload["recommendation"]["capped_by"] == "requested"
    assert "recommend 3 concurrent trial(s)" in payload["recommendation"]["reason"]
    assert payload["recommendation"]["reason"]


def test_capacity_apply_only_changes_player_setting_and_not_the_plan(
    context, run_factory
):
    run = run_factory(tasks=["write-greeting"], start=False)
    plan_before = context.store.get_run(run.run_id).plan
    assert plan_before is not None
    max_trials_before = context.store.get_run(run.run_id).spec.concurrency.max_trials

    service = _service(context)
    with _client(context, service) as client:
        response = client.post(
            "/api/v1/system/capacity:apply",
            json={"max_workers": 3, "reason": "test apply"},
            headers={"Idempotency-Key": "t6-capacity-apply"},
        )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["previous_max_workers"] == 2
    assert payload["max_workers"] == 3
    assert payload["running_plans_unchanged"] is True
    assert context.settings.max_workers == 3
    assert context.store.get_setting("max_workers") == 3

    with _client(context, service) as client:
        alias = client.post(
            "/api/v1/system/capacity:apply",
            json={"concurrency": 2, "reason": "alias"},
        )
    assert alias.status_code == 200, alias.text
    assert alias.json()["max_workers"] == 2
    assert context.settings.max_workers == 2

    stored = context.store.get_run(run.run_id)
    assert stored.plan.plan_hash == plan_before.plan_hash
    assert stored.spec.concurrency.max_trials == max_trials_before


def test_model_endpoint_health_never_returns_secrets(context, monkeypatch):
    monkeypatch.setenv("BENCHY_T6_SECRET", "super-secret-value")
    context.store.save_endpoint(
        ModelEndpoint(
            endpoint_id="ep_t6_secret",
            project_id=context.project.project_id,
            provider="openai-compatible",
            base_url="https://user:pass@example.test/v1?key=abc123#frag",
            api_key_ref="env://BENCHY_T6_SECRET",
            label="secret endpoint",
        )
    )

    health = _service(context).health()
    serialized = json.dumps(health, sort_keys=True)
    assert "super-secret-value" not in serialized
    assert "user:pass" not in serialized
    assert "key=abc123" not in serialized
    assert "BENCHY_T6_SECRET" not in serialized
    checks = {check["id"]: check for check in health["checks"]}
    models = checks["models"]["data"]
    row = next(item for item in models["endpoints"] if item["endpoint_id"] == "ep_t6_secret")
    assert row["key_present"] is True
    assert row["key_required"] is True
    assert row["base_url"] == "https://example.test/v1"
    assert models["keys_present"] >= 1
    assert models["keys_missing"] == 0
