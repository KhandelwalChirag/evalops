"""Performance smoke: the console must stay responsive with 50+ runs/trials.

This is a smoke test, not a benchmark: it seeds a realistic dashboard state
(55 runs, 110 trials) and asserts fixed wall-clock budgets for the API calls the
web console makes on first paint. Budgets are deliberately generous for CI
(shared runners are noisy) but tight enough to fail a pathological N+1 or a
full-table scan. The budget table is repeated in ``docs/LAUNCH-TEST-GATE.md``.
"""

from __future__ import annotations

import statistics
import time

import pytest

RUN_COUNT = 55
TRIALS_PER_RUN = 2
TRIALS_TOTAL = RUN_COUNT * TRIALS_PER_RUN

# Median and p95 budgets in milliseconds. See docs/LAUNCH-TEST-GATE.md.
BUDGETS_MS = {
    "dashboard_html": 300.0,
    "runs_list_50": 1500.0,
    "run_detail": 600.0,
    "trials_list": 700.0,
    "stats": 600.0,
    "system_health": 900.0,
}


def _measure(callable_, *, samples: int = 7) -> dict[str, float]:
    # Two warmups keep import/JIT/first-connection effects out of the sample.
    callable_(); callable_()
    values: list[float] = []
    for _ in range(samples):
        started = time.perf_counter()
        response = callable_()
        response.raise_for_status()
        values.append((time.perf_counter() - started) * 1000.0)
    ordered = sorted(values)
    p95_index = min(len(ordered) - 1, max(0, int(round(0.95 * (len(ordered) - 1)))))
    return {
        "median_ms": round(statistics.median(values), 2),
        "p95_ms": round(ordered[p95_index], 2),
        "max_ms": round(max(values), 2),
        "samples": float(len(values)),
    }


@pytest.fixture(scope="module")
def dashboard_state(tmp_path_factory):
    from benchy.benchmarks import ensure_builtins
    from benchy.config import Settings
    from benchy.context import AppContext
    from benchy.states import ManifestStatus
    from fastapi.testclient import TestClient

    from benchy.api import create_app

    home = tmp_path_factory.mktemp("perf-home")
    settings = Settings.load(home)
    settings.runtime = "simulated"
    settings.sim_delay = 0.0
    settings.auto_worker = False
    settings.max_workers = 2
    context = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        source = context.onboarding.resolve_source(
            project_id=context.project.project_id,
            repo_url="fixture://demo-harness",
        )
        _agent, record = context.onboarding.start_scan(
            source_id=source.source_id, benchmark_family="terminal-bench"
        )
        if record.status is ManifestStatus.GATED:
            record = context.onboarding.freeze(record.manifest_id)
        assert record.status is ManifestStatus.FROZEN

        builtins = ensure_builtins(context.store, settings, context.project.project_id)
        bmv = builtins["terminal_bench"]
        run_ids: list[str] = []
        for _ in range(RUN_COUNT):
            run = context.runs.create(
                project_id=context.project.project_id,
                harness_manifest_id=record.manifest_id,
                arms=[
                    {
                        "benchmark_version_id": bmv.benchmark_version_id,
                        "model_ids": ["fixture-model"],
                    }
                ],
                benchmark_version_id=bmv.benchmark_version_id,
                task_ids=list(bmv.task_ids[:TRIALS_PER_RUN]),
                trials_per_task=1,
                budget={"max_usd": 5.0},
                concurrency={"max_trials": 2, "max_per_node": 2},
                verification={"repeats": 2},
                metadata={"launch_perf": True},
            )
            context.runs.plan(run.run_id)
            context.runs.start(run.run_id)
            run_ids.append(run.run_id)

        assert len(context.store.list_runs(project_id=context.project.project_id,
                                           limit=RUN_COUNT + 1)) == RUN_COUNT
        total_trials = sum(len(context.store.list_trials(run_id)) for run_id in run_ids)
        assert total_trials == TRIALS_TOTAL, total_trials

        app = create_app(settings, context=context, start_worker=False)
        with TestClient(app) as client:
            yield client, run_ids[-1]
    finally:
        context.close()


def test_dashboard_responds_within_budget_with_50_plus_runs(dashboard_state):
    client, run_id = dashboard_state
    endpoints = {
        "dashboard_html": lambda: client.get("/"),
        "runs_list_50": lambda: client.get("/api/v1/runs?limit=50"),
        "run_detail": lambda: client.get(f"/api/v1/runs/{run_id}"),
        "trials_list": lambda: client.get(f"/api/v1/runs/{run_id}/trials?limit=2000"),
        "stats": lambda: client.get("/api/v1/stats"),
        "system_health": lambda: client.get("/api/v1/system/health"),
    }
    results = {name: _measure(call) for name, call in endpoints.items()}

    # Prove the measurement reflects the seeded state, not an empty database.
    listed = endpoints["runs_list_50"]().json()
    assert len(listed["items"]) == 50
    trials = endpoints["trials_list"]().json()
    assert len(trials["items"]) == TRIALS_PER_RUN
    assert "/assets/app.js" in endpoints["dashboard_html"]().text

    failures: list[str] = []
    report: dict[str, dict[str, float]] = {}
    for name, budget in BUDGETS_MS.items():
        measured = results[name]
        measured["budget_ms"] = budget
        measured["within_budget"] = measured["p95_ms"] <= budget
        report[name] = measured
        if not measured["within_budget"]:
            failures.append(
                f"{name}: p95 {measured['p95_ms']:.1f}ms > {budget:.0f}ms "
                f"(median {measured['median_ms']:.1f}ms)"
            )
    assert not failures, "\n".join(failures) + "\n" + repr(report)
    print("performance budget report:", report)


def test_run_list_pagination_remains_cheap_with_50_plus_runs(dashboard_state):
    client, _run_id = dashboard_state
    first = client.get("/api/v1/runs?limit=25")
    assert first.status_code == 200
    assert len(first.json()["items"]) == 25
    cursor = first.json()["next_cursor"]
    assert cursor
    started = time.perf_counter()
    second = client.get(f"/api/v1/runs?limit=25&cursor={cursor}")
    elapsed_ms = (time.perf_counter() - started) * 1000.0
    assert second.status_code == 200
    assert len(second.json()["items"]) == 25
    assert elapsed_ms <= BUDGETS_MS["runs_list_50"], (
        f"paginated list took {elapsed_ms:.1f}ms > {BUDGETS_MS['runs_list_50']:.0f}ms"
    )
