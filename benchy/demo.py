"""The acceptance demo: repo → gated harness → 2-task run → OOM recovery → bundle.

The demo uses the real fixture harness (a subprocess), the real gateway, real
verifier commands, real artifact hashing, and a planted OOM. The only fixture is
the deterministic upstream model: this is a reproducible product demo, not a
frontier-model benchmark claim.
"""

from __future__ import annotations

import socket
import time
from typing import Any, Optional

from benchy import build_info
from benchy.benchmarks import ensure_builtins
from benchy.context import AppContext
from benchy.domain import HarnessRecord, Run
from benchy.errors import Conflict
from benchy.states import ManifestStatus, RunStatus


def ensure_demo_harness(context: AppContext) -> HarnessRecord:
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id,
        repo_url="fixture://demo-harness",
        commit="",
        subdir=".",
    )
    for harness in context.store.list_harnesses(context.project.project_id):
        if (
            harness.status is ManifestStatus.FROZEN
            and harness.source_id == source.source_id
            and harness.manifest.get("source", {}).get("commit") == source.commit
        ):
            return harness
    agent, record = context.onboarding.start_scan(
        source_id=source.source_id, benchmark_family="terminal-bench"
    )
    if record.status is not ManifestStatus.GATED:
        raise Conflict(
            "the demo harness did not pass its gates: "
            + "; ".join(
                str(check.get("detail", ""))
                for check in (record.gate_report or {}).get("checks", [])
                if check.get("status") != "pass"
            )[:800]
        )
    return context.onboarding.freeze(record.manifest_id)


def start_demo_run(
    context: AppContext,
    *,
    inject_oom: bool = True,
    task_count: int = 2,
    trials_per_task: int = 1,
) -> Run:
    harness = ensure_demo_harness(context)
    builtins = ensure_builtins(context.store, context.settings, context.project.project_id)
    bmv = builtins["terminal_bench"]
    tasks = bmv.task_ids[: max(1, task_count)]
    metadata: dict[str, Any] = {
        # The demo is a fixture demo: it exercises the pipeline with the
        # deterministic local model, so it is labelled as a demo, never counted
        # as a model measurement.
        "kind": "demo",
        "demo": True,
        "inject": (
            {"oom": {"task_id": tasks[min(1, len(tasks) - 1)], "attempt": 1}}
            if inject_oom and len(tasks) > 1
            else {}
        ),
    }
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=harness.manifest_id,
        arms=[
            {
                "benchmark_version_id": bmv.benchmark_version_id,
                "model_ids": ["fixture-model"],
            }
        ],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=tasks,
        trials_per_task=trials_per_task,
        budget={
            "max_usd": 5.0,
            "max_prompt_tokens": 500_000,
            "max_completion_tokens": 50_000,
            "max_wall_clock_s": 900,
        },
        concurrency={"max_trials": 2, "max_per_node": 2},
        retries={"max_infra": 2, "max_verifier": 1},
        verification={"repeats": 2},
        metadata=metadata,
        idempotency_key="",
    )
    context.runs.plan(run.run_id)
    context.runs.start(run.run_id, reason="demo")
    return context.store.get_run(run.run_id)


def _execution_owner(context: AppContext, run_id: str) -> bool:
    """Whether a live worker of *this build* owns execution of the queue.

    Raises when a worker built from other code is alive: waiting for it is how
    a run silently became a mixed-code measurement (t_84f3c7ef). Refusing is the
    only honest answer — the number it would produce is not this process's.

    A live worker of this build owns the run: the caller must wait, not drain,
    because a second claimer would race it (and its startup recovery revokes the
    first worker's leases).
    """
    mine = build_info.executing_identity()
    ttl_s = max(15.0, float(context.settings.heartbeat_s) * 3)
    live = context.store.live_workers(ttl_s=ttl_s, host=socket.gethostname() or "localhost")
    foreign = [w for w in live if build_info.same_build(w.get("build"), mine) is not True]
    if foreign:
        other = foreign[0]
        context.store.append_event(
            run_id,
            "run.foreign_worker",
            {
                "worker_pid": other.get("pid"),
                "worker_build": other.get("build"),
                "this_build": mine,
            },
        )
        raise Conflict(
            f"run {run_id} would be executed by a worker built from other code: "
            f"{build_info.describe(other.get('build'))} (pid {other.get('pid')}) "
            f"while this process is {build_info.describe(mine)}. A run must not be "
            "finalised by a different build; stop that worker "
            "(ops/bin/benchy-service stop) and re-run."
        )
    return bool(live) or context.worker.running


def wait_for_run(context: AppContext, run_id: str, *, timeout_s: float = 120.0) -> Run:
    deadline = time.time() + timeout_s
    owned = False
    checked_at = 0.0
    while time.time() < deadline:
        run = context.store.get_run(run_id)
        report = context.store.get_report(run_id)
        bundle = (run.recovery or {}).get("bundle") or {}
        finalized = bool(report["md"]) and bool(bundle.get("path") or bundle.get("verified"))
        if run.status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED} and finalized:
            return run
        if run.status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED} and not finalized:
            context.runs.maybe_finalize(run_id)
        # Re-check the owner every couple of seconds: a foreign worker can start
        # after the run was submitted, and it must be caught before it executes
        # (or finalises) any trial of this run.
        if time.time() - checked_at >= 2.0:
            checked_at = time.time()
            owned = _execution_owner(context, run_id)
        if owned:
            time.sleep(0.1)
        else:
            try:
                context.worker.drain(timeout_s=min(5.0, max(1.0, deadline - time.time())))
            except Conflict:
                # A worker claimed the home between ownership checks. Re-check
                # now: a worker of this build means wait for it (do not drain
                # under it); a worker of another build raises from
                # _execution_owner, naming the build that would finalise the run.
                owned = _execution_owner(context, run_id)
                time.sleep(0.1)
                continue
            run = context.store.get_run(run_id)
            if run.status in {RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.CANCELLED}:
                report = context.store.get_report(run_id)
                bundle = (run.recovery or {}).get("bundle") or {}
                if report["md"] and bundle.get("path"):
                    return run
                context.runs.maybe_finalize(run_id)
            time.sleep(0.1)
    return context.store.get_run(run_id)


def run_demo(context: AppContext, *, timeout_s: float = 120.0) -> Run:
    run = start_demo_run(context)
    return wait_for_run(context, run.run_id, timeout_s=timeout_s)
