"""OSS-013 auto-concurrency for new runs.

Covers the four contract rules and the capacity edge cases:

1. the ``/system/capacity`` recommendation is used when the user is silent;
2. review shows the value and the reason (``recommended`` / ``explicit`` /
   ``default`` provenance);
3. an explicit user choice and an already-running plan are never changed;
4. worker concurrency changes only with explicit confirmation.

Capacity probes are injected, so no-Docker, low-memory, and one-CPU hosts are
deterministic. No test needs a live Docker daemon.
"""

from __future__ import annotations

from benchy.concurrency import (
    DEFAULT_CONCURRENCY,
    evaluate_capacity,
    read_capacity,
    resolve_concurrency,
)
from benchy.setup import SetupService
from benchy.states import RunStatus
from benchy.system_health import SystemHealthService


def _capacity(cpus: float = 8.0, memory_mb: int = 8192, max_containers: int = 8):
    return lambda: {
        "cpus": cpus,
        "memory_mb": memory_mb,
        "max_containers": max_containers,
    }


def _docker(*, cli_present: bool = True, reachable: bool = True):
    return lambda: {
        "cli_present": cli_present,
        "reachable": reachable,
        "server_version": "29.0.0" if reachable else "",
        "running": 0,
        "benchy_running": 0,
        "containers": [],
        "truncated": False,
        "error": "" if reachable else "Docker daemon is not reachable",
    }


def _session_body(builtins, **overrides):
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
    return body


# ---------------------------------------------------------------------------
# Rule 1: recommendation is used when the user does not set concurrency
# ---------------------------------------------------------------------------


def test_recommendation_is_used_when_user_is_silent():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(8, 8192, 8),
        docker_probe=_docker(),
        runtime="docker",
    )
    assert evaluation.recommendation.concurrency == 8
    assert evaluation.recommendation.capped_by == "cpu"

    resolution = resolve_concurrency(capacity=evaluation)

    assert resolution.source == "recommended"
    assert resolution.concurrency == evaluation.recommendation.concurrency == 8
    assert resolution.explicit is None
    assert "recommend 8 concurrent trial(s)" in resolution.reason
    payload = resolution.to_dict()
    assert payload["provenance"] == "recommended"
    assert payload["max_trials"] == payload["max_per_node"] == 8
    assert payload["applied_to"] == "run.spec.concurrency"
    assert payload["worker_concurrency_changed"] is False
    assert payload["warnings"] == []


# ---------------------------------------------------------------------------
# Rule 3a: an explicit user choice always wins and is never rewritten
# ---------------------------------------------------------------------------


def test_explicit_choice_wins_over_recommendation():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(1, 8192, 8),
        docker_probe=_docker(),
        runtime="process",
    )
    assert evaluation.recommendation.concurrency == 1

    resolution = resolve_concurrency(explicit=3, capacity=evaluation)

    assert resolution.source == "explicit"
    assert resolution.concurrency == 3
    assert resolution.explicit == 3
    assert resolution.recommended == 1
    assert "explicit choice" in resolution.reason
    assert "recommendation (1) was not applied" in resolution.reason
    assert resolution.to_dict()["provenance"] == "explicit"
    # The explicit value is kept, not clamped to the recommendation.
    assert resolution.to_dict()["max_trials"] == 3
    assert any("above the local recommendation" in w for w in resolution.warnings)


def test_explicit_choice_is_kept_even_when_capacity_is_zero():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(8, 8192, 8),
        docker_probe=_docker(cli_present=False, reachable=False),
        runtime="docker",
    )
    assert evaluation.recommendation.concurrency == 0

    resolution = resolve_concurrency(explicit=2, capacity=evaluation)

    assert resolution.source == "explicit"
    assert resolution.concurrency == 2
    assert resolution.blocked is True
    assert any("capacity currently recommends no concurrent trial" in w
               for w in resolution.warnings)


# ---------------------------------------------------------------------------
# Edge cases: no Docker, low memory, one CPU
# ---------------------------------------------------------------------------


def test_no_docker_is_zero_with_docker_reason_and_default_fallback():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(8, 8192, 8),
        docker_probe=_docker(cli_present=False, reachable=False),
        runtime="docker",
    )
    recommendation = evaluation.recommendation
    assert recommendation.concurrency == 0
    assert recommendation.capped_by == "docker"
    assert "Docker" in recommendation.reason and "not reachable" in recommendation.reason
    assert evaluation.facts.docker_reachable is False

    resolution = resolve_concurrency(capacity=evaluation)
    assert resolution.source == "default"
    assert resolution.concurrency == DEFAULT_CONCURRENCY
    assert resolution.blocked is True
    assert "built-in default" in resolution.reason
    assert any("Docker is required" in w for w in resolution.warnings)


def test_no_docker_does_not_block_process_runtime():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(4, 4096, 4),
        docker_probe=_docker(cli_present=False, reachable=False),
        runtime="process",
    )
    assert evaluation.recommendation.concurrency == 4
    resolution = resolve_concurrency(capacity=evaluation)
    assert resolution.source == "recommended"
    assert resolution.concurrency == 4


def test_low_memory_caps_concurrency_by_memory():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(8, 1024, 8),
        docker_probe=_docker(),
        runtime="process",
        per_task_memory_mb=512,
    )
    assert evaluation.recommendation.concurrency == 2
    assert evaluation.recommendation.capped_by == "memory"
    assert evaluation.recommendation.slots["memory"] == 2

    starved = evaluate_capacity(
        capacity_probe=_capacity(8, 256, 8),
        docker_probe=_docker(),
        runtime="process",
        per_task_memory_mb=512,
    )
    assert starved.recommendation.concurrency == 0
    assert starved.recommendation.capped_by == "insufficient_resources"
    fallback = resolve_concurrency(capacity=starved)
    assert fallback.source == "default"
    assert fallback.concurrency == DEFAULT_CONCURRENCY


def test_one_cpu_caps_concurrency_and_request_never_raises_it():
    evaluation = evaluate_capacity(
        capacity_probe=_capacity(1, 8192, 8),
        docker_probe=_docker(),
        runtime="process",
        per_task_cpus=1,
    )
    assert evaluation.recommendation.concurrency == 1
    assert evaluation.recommendation.capped_by == "cpu"
    assert evaluation.recommendation.slots["cpu"] == 1

    requested = evaluate_capacity(
        capacity_probe=_capacity(1, 8192, 8),
        docker_probe=_docker(),
        runtime="process",
        per_task_cpus=1,
        requested=4,
    )
    assert requested.recommendation.concurrency == 1
    assert requested.recommendation.requested == 4


def test_read_capacity_is_injectable_and_reports_facts():
    facts = read_capacity(
        capacity_probe=_capacity(2, 2048, 3),
        docker_probe=_docker(reachable=False),
        runtime="docker",
    )
    assert facts.cpus == 2.0
    assert facts.memory_mb == 2048
    assert facts.max_containers == 3
    assert facts.docker_reachable is False
    assert facts.runtime == "docker"
    assert facts.isolated is True
    assert facts.to_dict()["source"] == "benchy.planner.local_capacity"


# ---------------------------------------------------------------------------
# System capacity edge cases through the service (injected probes)
# ---------------------------------------------------------------------------


class _DockerGroups:
    driver = "docker"
    isolated = True


def _service(context, *, capacity, docker, groups=None):
    probes = {
        "version": lambda: "9.9.9",
        "worker": lambda: {
            "running": True,
            "holder_id": "worker_local_1",
            "node_id": "node_local_1",
            "executed": 0,
            "cycles": 0,
        },
        "runtime": lambda: {"driver": "docker", "configured": "docker", "isolated": True},
        "host": lambda: {
            "cpu": {"count": 8, "load_1m": 0.0, "load_per_cpu": 0.0},
            "memory": {"total_mb": 16384, "available_mb": 16384, "used_pct": 0.0},
            "disk": {"path": "/tmp", "total_mb": 1000, "free_mb": 500, "used_pct": 50.0},
        },
        "docker": docker,
        "capacity": capacity,
        "now": lambda: 1_800_000_000.0,
    }
    return SystemHealthService(
        settings=context.settings,
        store=context.store,
        worker=context.worker,
        groups=groups or _DockerGroups(),
        project_id=context.project.project_id,
        probes=probes,
    )


def test_system_capacity_reports_no_docker_and_low_resources(context):
    no_docker = _service(
        context,
        capacity=_capacity(8, 8192, 8),
        docker=_docker(cli_present=False, reachable=False),
    ).capacity()
    recommendation = no_docker["recommendation"]
    assert recommendation["concurrency"] == 0
    assert recommendation["capped_by"] == "docker"
    assert "Docker" in recommendation["reason"]

    low_memory = _service(
        context,
        capacity=_capacity(8, 1024, 8),
        docker=_docker(),
    ).capacity()
    assert low_memory["recommendation"]["concurrency"] == 2
    assert low_memory["recommendation"]["capped_by"] == "memory"

    one_cpu = _service(
        context,
        capacity=_capacity(1, 8192, 8),
        docker=_docker(),
    ).capacity()
    assert one_cpu["recommendation"]["concurrency"] == 1
    assert one_cpu["recommendation"]["capped_by"] == "cpu"


# ---------------------------------------------------------------------------
# Rule 2: review payload exposes value, provenance, and reason
# ---------------------------------------------------------------------------


def test_setup_options_exposes_capacity_recommendation_and_provenance(api_client):
    response = api_client.get("/api/v1/setup/options")
    assert response.status_code == 200, response.text
    capacity = response.json()["capacity"]

    assert capacity["recommendation"]["concurrency"] == capacity["suggested_concurrency"]
    assert capacity["concurrency"]["provenance"] == capacity["concurrency"]["source"]
    assert capacity["concurrency"]["source"] in {"recommended", "default"}
    assert capacity["concurrency"]["reason"]
    assert capacity["concurrency"]["recommended"] == capacity["recommendation"]["concurrency"]


def test_setup_session_and_run_use_the_recommendation(api_client, context, builtins):
    created = api_client.post(
        "/api/v1/setup/sessions", json=_session_body(builtins)
    )
    assert created.status_code == 201, created.text
    session = created.json()
    resolution = session["concurrency"]
    assert resolution["source"] in {"recommended", "default"}
    assert resolution["max_trials"] == resolution["concurrency"] >= 1
    assert resolution["reason"]
    assert resolution["immutable"] is False

    max_workers_before = context.settings.max_workers
    started = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:start", json={}
    )
    assert started.status_code == 202, started.text
    context.worker.drain(timeout_s=60)
    started_payload = api_client.get(
        f"/api/v1/setup/sessions/{session['session_id']}"
    ).json()
    assert started_payload["concurrency"]["immutable"] is True
    assert started_payload["concurrency"]["max_trials"] == resolution["max_trials"]

    run = context.store.get_run(started_payload["run_id"])
    assert run.spec.concurrency.max_trials == resolution["max_trials"]
    assert run.spec.concurrency.max_per_node == resolution["max_trials"]
    events = [e.kind for e in context.store.list_events(run.run_id, limit=200)]
    assert "run.concurrency_resolved" in events
    # Starting a run never applies worker concurrency.
    assert context.settings.max_workers == max_workers_before
    context.worker.drain(timeout_s=60)


def test_setup_explicit_concurrency_survives_start(api_client, context, builtins):
    created = api_client.post(
        "/api/v1/setup/sessions",
        json=_session_body(builtins, concurrency=5),
    )
    assert created.status_code == 201, created.text
    session = created.json()
    assert session["concurrency"]["source"] == "explicit"
    assert session["concurrency"]["max_trials"] == 5
    assert "explicit choice" in session["concurrency"]["reason"]

    started = api_client.post(
        f"/api/v1/setup/sessions/{session['session_id']}:start", json={}
    )
    assert started.status_code == 202, started.text
    context.worker.drain(timeout_s=60)
    started_payload = api_client.get(
        f"/api/v1/setup/sessions/{session['session_id']}"
    ).json()
    run = context.store.get_run(started_payload["run_id"])
    assert run.spec.concurrency.max_trials == 5
    assert run.spec.concurrency.max_per_node == 5
    assert started_payload["concurrency"]["source"] == "explicit"
    context.worker.drain(timeout_s=60)


# ---------------------------------------------------------------------------
# Review-time change + immutability once planned/running
# ---------------------------------------------------------------------------


def test_review_can_change_concurrency_then_it_is_immutable(
    api_client, context, builtins
):
    created = api_client.post(
        "/api/v1/setup/sessions", json=_session_body(builtins)
    )
    assert created.status_code == 201, created.text
    session_id = created.json()["session_id"]

    changed = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}", json={"concurrency": 4}
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["concurrency"]["source"] == "explicit"
    assert changed.json()["concurrency"]["max_trials"] == 4

    reset = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}",
        json={"use_recommendation": True},
    )
    assert reset.status_code == 200, reset.text
    assert reset.json()["concurrency"]["source"] in {"recommended", "default"}

    explicit = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}", json={"concurrency": 3}
    )
    assert explicit.status_code == 200, explicit.text

    started = api_client.post(
        f"/api/v1/setup/sessions/{session_id}:start", json={}
    )
    assert started.status_code == 202, started.text
    context.worker.drain(timeout_s=60)
    run_id = api_client.get(f"/api/v1/setup/sessions/{session_id}").json()["run_id"]
    stored_before = context.store.get_run(run_id)
    plan_hash = stored_before.plan.plan_hash

    locked = api_client.patch(
        f"/api/v1/setup/sessions/{session_id}", json={"concurrency": 6}
    )
    assert locked.status_code == 409, locked.text
    assert locked.json()["code"] == "CONFLICT"

    stored = context.store.get_run(run_id)
    assert stored.spec.concurrency.max_trials == 3
    assert stored.plan.plan_hash == plan_hash
    assert api_client.get(f"/api/v1/setup/sessions/{session_id}").json()[
        "concurrency"
    ]["immutable"] is True
    context.worker.drain(timeout_s=60)


def test_setup_review_handles_no_docker_low_memory_and_one_cpu(
    context, builtins
):
    no_docker = SetupService(
        context,
        capacity_probe=_capacity(8, 8192, 8),
        docker_probe=_docker(cli_present=False, reachable=False),
        runtime="docker",
    )
    options = no_docker.options()
    capacity = options["capacity"]
    assert capacity["recommendation"]["concurrency"] == 0
    assert capacity["recommendation"]["capped_by"] == "docker"
    assert capacity["concurrency"]["source"] == "default"
    assert capacity["concurrency"]["blocked"] is True

    session = no_docker.create_session(
        _session_body(builtins), project_id=context.project.project_id
    )
    assert session["concurrency"]["source"] == "default"
    assert session["concurrency"]["max_trials"] == DEFAULT_CONCURRENCY
    assert any("Docker is required" in warning for warning in session["warnings"])

    low_memory = SetupService(
        context,
        capacity_probe=_capacity(8, 1024, 8),
        docker_probe=_docker(),
        runtime="process",
    ).options()["capacity"]
    assert low_memory["recommendation"]["concurrency"] == 2
    assert low_memory["recommendation"]["capped_by"] == "memory"

    one_cpu = SetupService(
        context,
        capacity_probe=_capacity(1, 8192, 8),
        docker_probe=_docker(),
        runtime="process",
    ).options()["capacity"]
    assert one_cpu["recommendation"]["concurrency"] == 1
    assert one_cpu["recommendation"]["capped_by"] == "cpu"
    assert one_cpu["concurrency"]["source"] == "recommended"


def test_setup_review_explicit_value_wins_over_injected_recommendation(
    context, builtins
):
    service = SetupService(
        context,
        capacity_probe=_capacity(8, 8192, 8),
        docker_probe=_docker(),
        runtime="process",
    )
    session = service.create_session(
        _session_body(builtins, concurrency=3),
        project_id=context.project.project_id,
    )
    assert session["concurrency"]["recommended"] == 8
    assert session["concurrency"]["source"] == "explicit"
    assert session["concurrency"]["explicit"] == 3
    assert session["concurrency"]["max_trials"] == 3
    assert "recommendation (8) was not applied" in session["concurrency"]["reason"]


# ---------------------------------------------------------------------------
# Rule 4: worker concurrency only with explicit confirmation
# ---------------------------------------------------------------------------


def test_capacity_apply_requires_confirmation_for_a_recommendation(api_client, context):
    refused = api_client.post("/api/v1/system/capacity:apply", json={})
    assert refused.status_code == 422, refused.text
    assert refused.json()["code"] == "VALIDATION_FAILED"
    assert "confirm" in refused.json()["fields"]
    assert context.settings.max_workers == 2  # unchanged

    confirmed = api_client.post(
        "/api/v1/system/capacity:apply",
        json={"confirm": True, "reason": "test confirmation"},
    )
    assert confirmed.status_code == 200, confirmed.text
    payload = confirmed.json()
    assert payload["applied_from"] == "recommendation"
    assert payload["confirmed"] is True
    assert payload["requested_max_workers"] is None
    assert payload["max_workers"] >= 1
    assert context.settings.max_workers == payload["max_workers"]

    explicit = api_client.post(
        "/api/v1/system/capacity:apply",
        json={"max_workers": 3, "reason": "explicit without confirm flag"},
    )
    assert explicit.status_code == 200, explicit.text
    assert explicit.json()["applied_from"] == "explicit"
    assert explicit.json()["max_workers"] == 3
    assert context.settings.max_workers == 3


def test_capacity_apply_never_changes_a_running_plan(api_client, context, run_factory):
    run = run_factory(
        tasks=["write-greeting"],
        concurrency={"max_trials": 3, "max_per_node": 3},
    )
    context.worker.drain(timeout_s=60)
    before = context.store.get_run(run.run_id)
    assert before.status is RunStatus.COMPLETED
    plan_hash = before.plan.plan_hash
    spec_hash = before.spec.spec_hash

    applied = api_client.post(
        "/api/v1/system/capacity:apply",
        json={"max_workers": 4, "reason": "raise worker limit"},
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["running_plans_unchanged"] is True

    after = context.store.get_run(run.run_id)
    assert after.spec.concurrency.max_trials == 3
    assert after.spec.spec_hash == spec_hash
    assert after.plan.plan_hash == plan_hash
    assert context.settings.max_workers == 4


def test_setup_start_never_applies_worker_concurrency(api_client, context, builtins):
    before = context.settings.max_workers
    stored_before = context.store.get_setting("max_workers")
    created = api_client.post(
        "/api/v1/setup/sessions", json=_session_body(builtins)
    )
    assert created.status_code == 201, created.text
    started = api_client.post(
        f"/api/v1/setup/sessions/{created.json()['session_id']}:start", json={}
    )
    assert started.status_code == 202, started.text
    context.worker.drain(timeout_s=60)
    assert context.settings.max_workers == before
    assert context.store.get_setting("max_workers") == stored_before
    context.worker.drain(timeout_s=60)
