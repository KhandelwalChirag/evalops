"""Run orchestrator: expands a run into trials, supervises, finalizes evidence.

The orchestrator is a thin conductor. All the trust-critical logic lives in
the trial runner (state machine), the verifier (isolation), and the sentinel
(safety). This module schedules, applies the capability lattice's autonomous
actions, and assembles the final artifact set.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from evalops.adapters.base import HarnessAdapter
from evalops.core.events import EventLog
from evalops.core.evidence import ArtifactStore, RunManifest, export_bundle, verify_bundle
from evalops.core.models import FailureClass, RunConfig, Task, TrialResult, TrialState
from evalops.core.recipe import Recipe
from evalops.core.resources import fits, host_capacity, task_requirements
from evalops.core.secretstore import SecretStore
from evalops.exec.base import ExecutionProvider
from evalops.orchestrator.trial import TrialRunner
from evalops.report.audit import build_automation_audit
from evalops.report.report import build_summary, write_report
from evalops.supervisor.actions import ActionType
from evalops.supervisor.digest import build_digest
from evalops.supervisor.episodes import record_episode
from evalops.supervisor.llm import LlmSupervisor
from evalops.supervisor.sentinel import Sentinel, SentinelConfig
from evalops.state.store import RunStateStore, StateStoreError


@dataclass
class RunResult:
    run_id: str
    run_dir: str
    bundle_dir: str
    report_md: str
    report_json: str
    report_html: str
    manifest_digest: str
    bundle_ok: bool
    bundle_errors: list[str]
    summary: dict
    audit: dict
    results: list[TrialResult] = field(default_factory=list)


def _excluded_result(task_id: str, trial_index: int, reason: str, fclass: FailureClass) -> TrialResult:
    return TrialResult(
        task_id=task_id,
        trial_index=trial_index,
        state=TrialState.DEAD,
        excluded=True,
        exclude_reason=reason,
        failure_class=fclass,
    )


class RunOrchestrator:
    def __init__(
        self,
        *,
        provider: ExecutionProvider,
        adapter: HarnessAdapter,
        secrets: SecretStore,
        root_dir: str | Path,
        config: RunConfig,
        tasks: dict[str, Task],
        recipes: dict[str, Recipe],
        gateway_upstream: str = "",
        gateway_api_key: str = "",
        gateway_advertise_host: str = "",
        sentinel_config: Optional[SentinelConfig] = None,
        llm_supervisor: Optional[LlmSupervisor] = None,
    ):
        self.provider = provider
        self.adapter = adapter
        self.secrets = secrets
        self.root_dir = Path(root_dir)
        self.config = config
        self.tasks = tasks
        self.recipes = recipes
        self.gateway_upstream = gateway_upstream
        self.gateway_api_key = gateway_api_key
        self.gateway_advertise_host = gateway_advertise_host
        self.sentinel = Sentinel(sentinel_config)
        self.llm_supervisor = llm_supervisor

        missing = [tid for tid in config.tasks if tid not in tasks]
        if missing:
            raise ValueError(f"config references unknown tasks: {missing}")
        capabilities = adapter.capabilities()
        for task_id, task in tasks.items():
            recipe = recipes[task_id]
            if capabilities.needs_network and not recipe.network:
                raise ValueError(
                    f"adapter {capabilities.name!r} needs network but recipe for {task_id!r} "
                    f"has network=False; set task.network=true (and document why)"
                )

    def execute(self, on_progress=None, *, resume: bool = False) -> RunResult:
        config = self.config
        run_id = config.run_id
        run_dir = self.root_dir / run_id
        if (run_dir / "manifest.json").exists():
            raise ValueError(
                f"run_id {run_id!r} already exists in {run_dir}; runs are immutable — "
                f"choose a new run_id or remove the directory"
            )

        existing_run = run_dir.exists() and any(run_dir.iterdir())
        recovered = 0
        interrupted_rows: list[tuple[str, int, str]] = []
        if existing_run:
            if not resume:
                raise ValueError(
                    f"run directory {run_dir} contains an unfinished run; "
                    f"pass --resume to continue it, or choose a new --run-id"
                )
            state_path = run_dir / "state.sqlite3"
            if not state_path.exists():
                raise ValueError(
                    f"cannot resume {run_id!r}: no state.sqlite3 in {run_dir}. "
                    f"This run predates durable state; start a new run."
                )
            state = RunStateStore(state_path)
            record = state.get_run(run_id)
            if record is None:
                raise StateStoreError(
                    f"state.sqlite3 exists but has no run {run_id!r}; refusing to guess"
                )
            stored = {key: value for key, value in record.config.items() if key != "created_at"}
            current = {key: value for key, value in config.to_dict().items() if key != "created_at"}
            if stored != current:
                raise StateStoreError(
                    f"run {run_id!r} was started with a different configuration; "
                    f"a resumed run must measure the same thing"
                )
            # Keep the original timestamp for the report.
            config.created_at = float(record.config.get("created_at", config.created_at))
            interrupted_rows = state.interrupt_in_flight(
                run_id,
                reason="controller restarted before the trial reached a terminal state",
            )
            recovered = len(interrupted_rows)
        else:
            run_dir.mkdir(parents=True, exist_ok=True)
            state = RunStateStore(run_dir / "state.sqlite3")
            state.begin_run(run_id, config.to_dict(), created_at=config.created_at)

        store = ArtifactStore(run_dir / "evidence")
        events = EventLog(run_dir / "events.jsonl", on_append=state.append_event)
        if existing_run:
            # The JSONL write is fsynced before the mirror; a crash can leave it
            # ahead. Backfill rather than silently losing events.
            state.sync_events(events.read_all())
            for task_id, index, previous in interrupted_rows:
                trial_id = f"{task_id}__t{index}"
                events.append(
                    run_id,
                    "trial.state",
                    {
                        "from": previous,
                        "to": "INFRA_FAILED",
                        "reason": "controller restart",
                        "recovered": True,
                    },
                    trial_id=trial_id,
                )
                events.append(
                    run_id,
                    "trial.interrupted",
                    {"reason": "controller restarted mid-trial", "previous_state": previous},
                    trial_id=trial_id,
                )
        manifest = RunManifest(run_id, config.to_dict())
        if existing_run:
            events.append(
                run_id,
                "run.resumed",
                {
                    "tasks": list(self.tasks),
                    "interrupted_trials": recovered,
                    "completed_trials": len(state.completed_keys(run_id)),
                },
            )
        else:
            events.append(run_id, "run.started", {"config": config.to_dict(), "tasks": list(self.tasks)})

        order = [tid for tid in config.tasks]
        trials_total = len(order) * config.trials_per_task

        stored_results = state.load_results(run_id) if existing_run else []
        stored_by_key = {(r.task_id, r.trial_index): r for r in stored_results}
        result_by_key: dict[tuple[str, int], TrialResult] = dict(stored_by_key)
        results: list[TrialResult] = list(stored_results)
        quarantined: set[str] = {
            r.task_id for r in stored_results if "quarantined" in r.exclude_reason
        }
        stop_all = False
        stop_reason = ""
        spent = sum(r.cost_usd for r in stored_results)

        plan = [(task_id, index) for task_id in order for index in range(config.trials_per_task)]
        # Work is grouped by task: trials of one task stay sequential (they
        # share a quarantine and a budget), while different tasks may run on
        # different workers at the same time.
        groups: list[tuple[str, list[int]]] = [
            (
                task_id,
                [index for index in range(config.trials_per_task) if (task_id, index) not in stored_by_key],
            )
            for task_id in order
        ]
        groups = [(task_id, indices) for task_id, indices in groups if indices]

        def checks(task_id: str) -> Optional[tuple[str, FailureClass]]:
            """Sentinel, budget and quarantine — always evaluated on the main thread."""
            nonlocal stop_all, stop_reason
            if not stop_all and task_id not in quarantined:
                digest = build_digest(
                    run_id=run_id,
                    results=results,
                    budget=config.budget_usd,
                    trials_total=trials_total,
                    quarantined=quarantined,
                )
                actions = self.sentinel.evaluate(digest)
                for action in actions:
                    record_episode(events, run_id, trigger="sentinel", action=action)
                    if action.type == ActionType.KILL:
                        stop_all, stop_reason = True, action.reason
                    elif action.type == ActionType.PAUSE:
                        stop_all, stop_reason = True, f"paused: {action.reason}"
                    elif action.type == ActionType.QUARANTINE_TASK and action.task_id:
                        quarantined.add(action.task_id)

                # Proposal-only LLM diagnosis. Never changes state; if the model
                # is down, propose() returns [] and the run continues.
                #
                # Ordering is deliberate: the deterministic sentinel is
                # evaluated first, and an LLM call is only made when the run
                # actually carries a signal. A healthy run costs zero supervisor
                # tokens, and a rule that already fired is not second-guessed by
                # a model.
                deterministic_action = bool(actions)
                should_diagnose = bool(digest.error_clusters or digest.anomalies)
                if (
                    self.llm_supervisor is not None
                    and not stop_all
                    and not deterministic_action
                    and should_diagnose
                ):
                    for proposal in self.llm_supervisor.propose(digest):
                        record_episode(events, run_id, trigger="llm-supervisor", action=proposal, status="proposed")

            if stop_all:
                return f"run stopped: {stop_reason}", FailureClass.BUDGET_EXHAUSTED
            if task_id in quarantined:
                return (
                    "task quarantined after repeated infrastructure failures",
                    FailureClass.INFRA_SANDBOX,
                )
            if spent >= config.budget_usd >= 0:
                return (
                    f"budget exhausted: spent {spent:.4f} of {config.budget_usd:.2f}",
                    FailureClass.BUDGET_EXHAUSTED,
                )
            return None

        def exclude(task_id: str, index: int, reason: str, failure_class: FailureClass) -> TrialResult:
            result = _excluded_result(task_id, index, reason, failure_class)
            events.append(
                run_id,
                "trial.excluded",
                {"reason": reason, "failure_class": failure_class.value},
                trial_id=f"{task_id}__t{index}",
            )
            state.save_result(run_id, result)
            return result

        def run_one(task_id: str, index: int) -> TrialResult:
            key = (task_id, index)
            if key in stored_by_key:
                return stored_by_key[key]
            task = self.tasks[task_id]
            recipe = self.recipes[task_id]
            runner = TrialRunner(
                provider=self.provider,
                adapter=self.adapter,
                secrets=self.secrets,
                store=store,
                events=events,
                manifest=manifest,
                config=config,
                gateway_upstream=self.gateway_upstream,
                gateway_api_key=self.gateway_api_key,
                gateway_advertise_host=self.gateway_advertise_host,
                state=state,
            )
            return runner.run(task, recipe, index)

        def run_group(task_id: str, indices: list[int]) -> list[TrialResult]:
            """Runs every trial of one task, in order, on the calling thread."""
            return [run_one(task_id, index) for index in indices]

        max_workers = max(1, int(config.max_workers))
        capacity = host_capacity()
        node_plan = {
            "cpus": capacity.cpus,
            "memory_mb": capacity.memory_mb,
            "workers": max_workers,
        }
        if max_workers == 1 or len(groups) <= 1:
            # Sequential: every scheduling decision (sentinel, quarantine,
            # budget) is taken before each individual trial.
            for task_id, index in plan:
                if (task_id, index) in stored_by_key:
                    # Already terminal in a previous process; the checkpoint is
                    # the result, and re-running would spend tokens for nothing.
                    continue
                skip = checks(task_id)
                if skip:
                    result = exclude(task_id, index, skip[0], skip[1])
                    results.append(result)
                    result_by_key[(task_id, index)] = result
                    if on_progress:
                        on_progress(task_id, index, result)
                    continue
                result = run_one(task_id, index)
                results.append(result)
                result_by_key[(task_id, index)] = result
                spent += result.cost_usd
                if on_progress:
                    on_progress(task_id, index, result)
        else:
            # Local multi-node: several tasks in flight, one worker per slot.
            # The scheduler stays on this thread so the sentinel, the budget and
            # the quarantine keep their sequential, auditable semantics.
            # Difference from sequential mode: a task is checked once, when it
            # is dispatched, so quarantine and budget apply to work that has
            # not started yet.
            capacity = host_capacity()
            used_cpus = 0.0
            used_memory_mb = 0.0
            collected: dict[tuple[str, int], TrialResult] = dict(stored_by_key)
            pending = list(groups)
            running: dict[Future, tuple[str, list[int], float, float]] = {}
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                while pending or running:
                    while pending and len(running) < max_workers:
                        task_id, indices = pending[0]
                        want_cpus, want_memory_mb = task_requirements(
                            self.recipes[task_id].resources
                        )
                        if not fits(capacity, used_cpus, used_memory_mb, want_cpus, want_memory_mb):
                            if running:
                                # The node is full: wait for a slot instead of
                                # oversubscribing the machine.
                                break
                            # Idle and it still does not fit: the task asks for
                            # more than this node has. Measuring it anyway would
                            # report a result under resources it did not ask for.
                            pending.pop(0)
                            reason = (
                                f"task requires {want_cpus:g} cpu / {want_memory_mb:.0f} MB; "
                                f"local node provides {capacity.cpus:g} cpu / {capacity.memory_mb:.0f} MB"
                            )
                            for index in indices:
                                result = exclude(task_id, index, reason, FailureClass.INFRA_ENV)
                                collected[(task_id, index)] = result
                                if on_progress:
                                    on_progress(task_id, index, result)
                            continue
                        pending.pop(0)
                        skip = checks(task_id)
                        if skip:
                            for index in indices:
                                result = exclude(task_id, index, skip[0], skip[1])
                                collected[(task_id, index)] = result
                                if on_progress:
                                    on_progress(task_id, index, result)
                            continue
                        future = pool.submit(run_group, task_id, indices)
                        running[future] = (task_id, indices, want_cpus, want_memory_mb)
                        used_cpus += want_cpus
                        used_memory_mb += want_memory_mb
                    if not running:
                        continue
                    done, _ = wait(list(running), return_when=FIRST_COMPLETED)
                    for future in done:
                        task_id, indices, want_cpus, want_memory_mb = running.pop(future)
                        used_cpus -= want_cpus
                        used_memory_mb -= want_memory_mb
                        for index, result in zip(indices, future.result()):
                            collected[(task_id, index)] = result
                            spent += result.cost_usd
                            if on_progress:
                                on_progress(task_id, index, result)
            results = [collected[key] for key in plan]

        # --- finalize ----------------------------------------------------------
        if max_workers == 1 or len(groups) <= 1:
            # Completion order (stored checkpoints first, then new work) is not
            # the plan order; reports are deterministic, so restore it.
            results = [result_by_key[key] for key in plan]
        summary = build_summary(results)
        audit = build_automation_audit(events, results)
        env_hashes = sorted({r.env_hash for r in results if r.env_hash})

        manifest.extra = {
            "summary": summary,
            "audit": audit,
            "env_hashes": env_hashes,
            "node": node_plan,
            "recovery": {
                "resumed": existing_run,
                "interrupted_trials": recovered,
                "resume_mode": "trial_boundary" if existing_run else "none",
                "state_store": "sqlite",
            },
        }
        results_artifact = store.put_json([r.to_dict() for r in results], "results.json")
        manifest.add(results_artifact)
        manifest_digest = manifest.digest()
        manifest.save(run_dir / "manifest.json")

        bundle_dir = run_dir / "bundle"
        export_bundle(manifest, store, events.path, bundle_dir)
        bundle_ok, bundle_errors, _ = verify_bundle(bundle_dir)

        report_md, report_json, report_html = write_report(
            run_dir,
            run_id=run_id,
            config=config,
            summary=summary,
            results=results,
            audit=audit,
            manifest_digest=manifest_digest,
            env_hashes=env_hashes,
            bundle_ok=bundle_ok,
            bundle_errors=bundle_errors,
        )

        events.append(
            run_id,
            "run.finished",
            {"summary": summary, "bundle_ok": bundle_ok, "manifest_digest": manifest_digest},
        )
        state.set_status(run_id, "COMPLETED")
        state.close()

        return RunResult(
            run_id=run_id,
            run_dir=str(run_dir),
            bundle_dir=str(bundle_dir),
            report_md=report_md,
            report_json=report_json,
            report_html=report_html,
            manifest_digest=manifest_digest,
            bundle_ok=bundle_ok,
            bundle_errors=bundle_errors,
            summary=summary,
            audit=audit,
            results=results,
        )
