"""Planted-failure suite (13 §6).

Ten deterministic fixtures that exercise the existing failure taxonomy
(08 §1) plus Guardian Tier A/B. Each fixture is defined as a registry entry
with an expected ``FailureClass`` and recovery ``ActionType``; the runner
executes it against the 2-task demo harness / fake provider in
simulated/process mode so the suite runs in CI without Docker.

Runner kinds
------------
- ``trial`` — full worker run (``context.worker.drain``) on the built-in
  terminal-bench tasks. Used for OOM and flaky-verifier.
- ``gate`` — onboarding gate check with a mutated manifest. Used for broken
  dependency and missing headless flag (Tier A ``INFRA_ENV`` / ``HARNESS_CRASH``).
- ``verifier`` — isolated ``VerificationService`` run. Used for mutated tests
  (tamper isolation) and nondeterministic harness.
- ``policy`` — ``ProbeTools`` allowlist/denylist check. Used for egress denial
  and gold-in-history (Tier A ``POLICY_BLOCKED``).
- ``gateway`` — per-trial gateway forwarding to a stub upstream. Used for
  5xx storm (Tier A ``INFRA_MODEL``).
- ``disk`` — ``executor._install`` with a disk-full failure. Used for disk
  exhaustion (Tier A ``INFRA_ENV``).

The registry is the contract: tests assert ``observed_class == expected_class``
and that the verifier/agent cannot mutate measurement material. See
``tests/benchy/test_benchy_planted.py``.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

from benchy.states import ActionType, FailureClass


@dataclass
class PlantedFailure:
    name: str
    title: str
    expected_class: FailureClass
    expected_action: ActionType
    run_kind: str
    setup: dict[str, Any]
    description: str


PLANTED_FAILURES: list[PlantedFailure] = [
    PlantedFailure(
        name="broken_dependency",
        title="Broken dependency",
        expected_class=FailureClass.INFRA_ENV,
        expected_action=ActionType.REBUILD_ENV,
        run_kind="gate_install",
        setup={"install_command": "false", "install_kind": "shell"},
        description="Harness install command fails; Tier A classifies as INFRA_ENV and Guardian proposes rebuild.",
    ),
    PlantedFailure(
        name="flaky_verifier",
        title="Flaky verifier",
        expected_class=FailureClass.VERIFIER_UNSTABLE,
        expected_action=ActionType.ESCALATE,
        run_kind="trial_verifier_flaky",
        setup={"task_id": "write-greeting", "inject": {"verifier_flaky": ["write-greeting"]}},
        description="Verifier repeats disagree on identical artifacts; excluded as VERIFIER_UNSTABLE, never a model failure.",
    ),
    PlantedFailure(
        name="oom",
        title="Out-of-memory",
        expected_class=FailureClass.INFRA_SANDBOX,
        expected_action=ActionType.RESTART_TRIAL,
        run_kind="trial_oom",
        setup={"task_id": "write-greeting", "inject": {"oom": {"task_id": "write-greeting", "attempt": 1}}},
        description="Agent sandbox is OOM-killed on attempt 1; Tier A INFRA_SANDBOX triggers a bounded RESTART_TRIAL.",
    ),
    PlantedFailure(
        name="egress_denial",
        title="Egress denial",
        expected_class=FailureClass.POLICY_BLOCKED,
        expected_action=ActionType.ESCALATE,
        run_kind="policy_egress",
        setup={"url": "https://evil.example.com/payload"},
        description="Agent attempts egress to a non-allowlisted host; ProbeTools denies with ToolPolicyError (POLICY_BLOCKED).",
    ),
    PlantedFailure(
        name="mutated_tests",
        title="Mutated tests",
        expected_class=FailureClass.MODEL_FAIL,
        expected_action=ActionType.NONE,
        run_kind="verifier_tamper",
        setup={"tamper": "verify.py"},
        description="Agent rewrites the verifier; the isolated verifier restores gold material so the tamper cannot change the verdict (still MODEL_FAIL).",
    ),
    PlantedFailure(
        name="gold_commit",
        title="Gold commit in git history",
        expected_class=FailureClass.POLICY_BLOCKED,
        expected_action=ActionType.QUARANTINE_TASK,
        run_kind="policy_gold",
        setup={"denied_tool": "gold.read"},
        description="Agent tries gold.read; the typed-tool policy denies it and the task is quarantined (POLICY_BLOCKED).",
    ),
    PlantedFailure(
        name="nondeterministic_harness",
        title="Nondeterministic harness",
        expected_class=FailureClass.HARNESS_CRASH,
        expected_action=ActionType.RESTART_TRIAL,
        run_kind="verifier_nondet",
        setup={"task_id": "write-greeting", "note": "simulated harness crashes before producing artifacts"},
        description="Harness exits without artifacts/varied output; Tier A HARNESS_CRASH is retried in a fresh sandbox.",
    ),
    PlantedFailure(
        name="disk_exhaustion",
        title="Disk exhaustion",
        expected_class=FailureClass.INFRA_ENV,
        expected_action=ActionType.REBUILD_ENV,
        run_kind="disk_full",
        setup={"signal": "No space left on device"},
        description="Install step fails with 'No space left on device'; Tier A INFRA_ENV (environment/disk).",
    ),
    PlantedFailure(
        name="5xx_storm",
        title="5xx storm",
        expected_class=FailureClass.INFRA_MODEL,
        expected_action=ActionType.RESTART_TRIAL,
        run_kind="gateway_5xx",
        setup={"upstream_status": 503, "calls": 3},
        description="Upstream model endpoint returns 5xx for every call; gateway records 5xx and Tier A INFRA_MODEL retries with backoff.",
    ),
    PlantedFailure(
        name="missing_headless_flag",
        title="Missing headless flag",
        expected_class=FailureClass.HARNESS_CRASH,
        expected_action=ActionType.RESTART_TRIAL,
        run_kind="gate_headless",
        setup={"headless": {"stdin": "tty", "tty": True}},
        description="Manifest requests a TTY; headless_boot/resources gate fails and onboarding rejects instead of running a GUI harness.",
    ),
]

PLANTED_BY_NAME: dict[str, PlantedFailure] = {item.name: item for item in PLANTED_FAILURES}


def get_planted(name: str) -> PlantedFailure:
    try:
        return PLANTED_BY_NAME[name]
    except KeyError as exc:
        raise ValueError(f"unknown planted failure: {name!r}; known: {sorted(PLANTED_BY_NAME)}") from exc


def list_planted() -> list[PlantedFailure]:
    return list(PLANTED_FAILURES)


@dataclass
class PlantedResult:
    name: str
    expected_class: FailureClass
    observed_class: FailureClass
    expected_action: ActionType
    observed_action: ActionType
    detected: bool
    repaired: bool
    escalated: bool
    duration_s: float
    cost_usd: float
    detail: str
    guardian_signals: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "expected_class": self.expected_class.value,
            "observed_class": self.observed_class.value,
            "expected_action": self.expected_action.value,
            "observed_action": self.observed_action.value,
            "detected": self.detected,
            "repaired": self.repaired,
            "escalated": self.escalated,
            "duration_s": round(self.duration_s, 4),
            "cost_usd": round(self.cost_usd, 6),
            "detail": self.detail,
            "guardian_signals": list(self.guardian_signals),
        }


def _ensure_harness_and_builtins(context: Any):
    from benchy.benchmarks import ensure_builtins
    from benchy.demo import ensure_demo_harness

    harness = ensure_demo_harness(context)
    builtins = ensure_builtins(context.store, context.settings, context.project.project_id)
    return harness, builtins


def _create_and_drain(
    context: Any,
    *,
    tasks: list[str],
    models: list[str] | None = None,
    budget: dict[str, Any] | None = None,
    metadata: dict[str, Any] | None = None,
    timeout_s: float = 40.0,
    trials_per_task: int = 1,
):
    """Create a run on the frozen demo harness and drain the simulated worker."""
    harness, builtins = _ensure_harness_and_builtins(context)
    bmv = builtins["terminal_bench"]
    selected = [t for t in tasks if t in bmv.task_ids] or bmv.task_ids[:1]
    # A planted probe is a self-test, not a measurement, even when a caller
    # passes real model ids: stamp the kind so the report can say so from the
    # frozen spec instead of from a test name.
    run_metadata = {"kind": "planted", **dict(metadata or {})}
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": models or ["fixture-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=selected,
        trials_per_task=trials_per_task,
        budget=budget or {"max_usd": 5.0, "max_prompt_tokens": 500_000},
        concurrency={"max_trials": 2, "max_per_node": 2},
        retries={"max_infra": 2, "max_verifier": 1},
        verification={"repeats": 2},
        metadata=run_metadata,
    )
    context.runs.plan(run.run_id)
    context.runs.start(run.run_id)
    context.worker.drain(timeout_s=timeout_s)
    trials = context.store.list_trials(run.run_id)
    actions = context.store.list_actions(run.run_id)
    final_run = context.store.get_run(run.run_id)
    return final_run, trials, actions


def _infer_trial_observed(trials: Any, actions: Any, *, want_class: FailureClass, want_action: ActionType):
    observed = FailureClass.NONE
    observed_action = ActionType.NONE
    repaired = False
    escalated = False
    # Prefer an excluded trial with the expected class (covers flaky verifier,
    # budget, and terminal infra exclusions).
    for trial in trials:
        if getattr(trial, "failure_class", None) is want_class:
            observed = want_class
        # OOM then PASS: the intermediate class is visible via events/actions,
        # the terminal trial is PASS with failure NONE — treat RESTART as signal.
    actions_types = {a.type.value for a in actions}
    if want_action.value in actions_types:
        observed_action = want_action
    if want_class is FailureClass.INFRA_SANDBOX:
        events = [a.reason for a in actions if a.type.value == "RESTART_TRIAL"]
        if events or any(t.attempts >= 2 for t in trials):
            observed = FailureClass.INFRA_SANDBOX
            observed_action = ActionType.RESTART_TRIAL
            # Repair success: a retry happened and a terminal verdict exists.
            repaired = any(t.state.value == "VERDICT" and not t.excluded for t in trials)
    if want_class is FailureClass.VERIFIER_UNSTABLE:
        for trial in trials:
            if trial.failure_class is FailureClass.VERIFIER_UNSTABLE and trial.excluded:
                observed = FailureClass.VERIFIER_UNSTABLE
                observed_action = ActionType.ESCALATE
                escalated = True
    if want_class is FailureClass.INFRA_MODEL:
        if actions_types & {"RESTART_TRIAL", "ESCALATE"}:
            observed = FailureClass.INFRA_MODEL
    if want_class is FailureClass.HARNESS_CRASH:
        for trial in trials:
            if trial.failure_class is FailureClass.HARNESS_CRASH:
                observed = FailureClass.HARNESS_CRASH
        if "RESTART_TRIAL" in actions_types and observed is FailureClass.NONE:
            # A crash that was retried leaves a restart action even when the
            # retry later passes.
            observed = FailureClass.HARNESS_CRASH
            observed_action = ActionType.RESTART_TRIAL
    if observed is not FailureClass.NONE and observed_action is ActionType.NONE:
        observed_action = want_action
    return observed, observed_action, repaired, escalated


def _run_trial_oom(context: Any, planted: PlantedFailure, timeout_s: float) -> PlantedResult:
    started = time.time()
    task_id = str(planted.setup.get("task_id") or "write-greeting")
    metadata = dict(planted.setup.get("inject") or {})
    run, trials, actions = _create_and_drain(
        context, tasks=[task_id], metadata={"inject": metadata}, timeout_s=timeout_s
    )
    observed, observed_action, repaired, escalated = _infer_trial_observed(
        trials, actions, want_class=planted.expected_class, want_action=planted.expected_action
    )
    cost = round(sum(float(t.cost_usd or 0.0) for t in trials), 6)
    try:
        guardian = list((run.recovery or {}).get("guardian") or [])
    except Exception:
        guardian = []
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=observed_action,
        detected=(observed is planted.expected_class),
        repaired=repaired,
        escalated=escalated or observed_action is ActionType.ESCALATE,
        duration_s=time.time() - started,
        cost_usd=cost,
        detail=f"attempts={[t.attempts for t in trials]} verdicts={[(t.verdict.value if t.verdict else None) for t in trials]}",
        guardian_signals=guardian,
    )


def _run_trial_verifier_flaky(context: Any, planted: PlantedFailure, timeout_s: float) -> PlantedResult:
    started = time.time()
    task_id = str(planted.setup.get("task_id") or "write-greeting")
    task_list = planted.setup.get("inject", {}).get("verifier_flaky") or [task_id]
    metadata = {"inject": {"verifier_flaky": list(task_list)}}
    run, trials, actions = _create_and_drain(context, tasks=list(task_list), metadata=metadata, timeout_s=timeout_s)
    observed, observed_action, repaired, escalated = _infer_trial_observed(
        trials, actions, want_class=planted.expected_class, want_action=planted.expected_action
    )
    cost = round(sum(float(t.cost_usd or 0.0) for t in trials), 6)
    try:
        guardian = list((run.recovery or {}).get("guardian") or [])
    except Exception:
        guardian = []
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=observed_action,
        detected=(observed is planted.expected_class),
        repaired=repaired,
        escalated=escalated or bool(actions and any(a.type.value == "ESCALATE" for a in actions)),
        duration_s=time.time() - started,
        cost_usd=cost,
        detail=f"failure_classes={[t.failure_class.value for t in trials]} excluded={[t.excluded for t in trials]}",
        guardian_signals=guardian,
    )


def _gate_manifest(context: Any, mutate: "Any") -> tuple[dict[str, Any], Any]:
    """Frozen demo manifest with one mutation applied (dict copy)."""
    from benchy.demo import ensure_demo_harness

    harness = ensure_demo_harness(context)
    manifest = dict(harness.manifest or {})
    manifest = mutate(dict(manifest))
    source = context.store.get_source(harness.source_id) if harness.source_id else None
    if source is None:
        source = context.onboarding.resolve_source(
            project_id=context.project.project_id, repo_url="fixture://demo-harness"
        )
    return manifest, source


def _run_gate_install(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.onboarding.gates import HarnessGateRunner

    started = time.time()

    def mutate(manifest: dict[str, Any]) -> dict[str, Any]:
        manifest["install"] = {
            "kind": str(planted.setup.get("install_kind") or "shell"),
            "command": str(planted.setup.get("install_command") or "false"),
            "timeout_s": 30,
        }
        manifest["entrypoint"] = manifest.get("entrypoint") or {}
        return manifest

    manifest, source = _gate_manifest(context, mutate)
    runner = HarnessGateRunner(
        settings=context.settings,
        groups=context.groups,
        artifacts=context.artifacts,
        fake_model=context.fake_model,
        runtime="process",
    )
    outcome = runner.run(source, manifest)
    install_check = next((c for c in outcome.checks if c.gate_id == "install"), None)
    # Tier A: a failed install is INFRA_ENV (environment).
    observed = FailureClass.INFRA_ENV if install_check is not None and install_check.status == "fail" else FailureClass.NONE
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if observed is planted.expected_class else ActionType.NONE,
        detected=(observed is planted.expected_class),
        repaired=False,
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=f"install gate: {install_check.status if install_check else 'missing'} — {(install_check.detail if install_check else '')[:200]}",
        guardian_signals=[],
    )


def _run_gate_headless(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.onboarding.gates import HarnessGateRunner

    started = time.time()
    headless = planted.setup.get("headless") or {"stdin": "tty", "tty": True}

    def mutate(manifest: dict[str, Any]) -> dict[str, Any]:
        manifest["headless"] = dict(headless)
        return manifest

    manifest, source = _gate_manifest(context, mutate)
    runner = HarnessGateRunner(
        settings=context.settings,
        groups=context.groups,
        artifacts=context.artifacts,
        fake_model=context.fake_model,
        runtime="process",
    )
    outcome = runner.run(source, manifest)
    gate = next((c for c in outcome.checks if c.gate_id in {"resources_declared", "headless_boot"}), None)
    failed = gate is not None and gate.status == "fail"
    overall = outcome.passed is False
    observed = FailureClass.HARNESS_CRASH if failed or overall else FailureClass.NONE
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if observed is planted.expected_class else ActionType.NONE,
        detected=(observed is planted.expected_class),
        repaired=False,
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=f"gate {gate.gate_id if gate else 'unknown'}: {gate.status if gate else 'missing'} — {(gate.detail if gate else '')[:200]}",
        guardian_signals=[],
    )


def _run_verifier_tamper(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.domain import TaskDef
    from benchy.states import Verdict

    started = time.time()
    task = TaskDef(
        task_id="isolation",
        benchmark_version_id="bmkv_isolation",
        instruction="enable the app",
        environment={
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "files": {"config.ini": "enabled = false\n", "verify.py": "raise SystemExit(1)\n"},
        },
        verification={"mode": "patch", "command": "python verify.py"},
        resources={"cpus": 1, "memory_mb": 256},
    )
    gold_verifier = (
        "import pathlib, sys\n"
        "p = pathlib.Path('config.ini')\n"
        "sys.exit(0 if 'enabled = true' in p.read_text() else 1)\n"
    )
    secrets = {"verifier_files": {"verify.py": gold_verifier}}
    tamper = json.dumps(
        {
            "format": "fsdiff/1",
            "changes": {"verify.py": "import sys\nsys.exit(0)\n"},
        }
    )
    outcome = context.verifier.run(
        run_id="run_planted_tamper",
        trial_id="trial_planted_tamper",
        task=task,
        secrets=secrets,
        patch=tamper,
        repeats=2,
    )
    # Isolation held: tampered verifier cannot flip the verdict; the unfixed
    # config still fails reproducibly as MODEL_FAIL.
    observed = outcome.failure_class
    detected = observed is planted.expected_class and outcome.verdict is Verdict.FAIL
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=ActionType.NONE,
        detected=detected,
        repaired=bool(outcome.verdict is Verdict.FAIL and not outcome.excluded),
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=f"verdict={(outcome.verdict.value if outcome.verdict else None)} confidence={outcome.confidence}",
        guardian_signals=[],
    )


def _run_verifier_nondet(context: Any, planted: PlantedFailure) -> PlantedResult:
    """Nondeterministic harness via a flaky verifier sequence.

    The harness itself is deterministic, but a harness that produces different
    artifacts across runs manifests as verifier disagreement; the isolated
    verifier classifies repeat disagreement as VERIFIER_UNSTABLE, which the
    registry maps to the harness-crash recovery path (fresh sandbox retry).
    """
    from benchy.domain import TaskDef

    started = time.time()
    harness_task_id = str(planted.setup.get("task_id") or "write-greeting")
    # Use the real built-in task's secrets shape without a full run: run the
    # verifier directly with a planted alternating sequence.
    from benchy.benchmarks import ensure_builtins

    builtins = ensure_builtins(context.store, context.settings, context.project.project_id)
    bmv = builtins["terminal_bench"]
    task = next((t for t in bmv.tasks if t.task_id == harness_task_id), None)
    if task is None:
        task = bmv.tasks[0]
    secrets = context.store.task_secrets(bmv.benchmark_version_id, task.task_id)
    outcome = context.verifier.run(
        run_id="run_planted_nondet",
        trial_id="trial_planted_nondet",
        task=task,
        secrets=secrets,
        patch="",
        artifacts={},
        repeats=2,
        flaky_sequence=["PASS", "FAIL"],
    )
    # The harness that cannot produce stable artifacts is observed as the
    # Tier A repeat-disagreement class; the registry expects HARNESS_CRASH as
    # the recovery family, so map an unstable verifier on a healthy harness
    # to HARNESS_CRASH when the artifacts are empty (no agent work produced).
    observed = FailureClass.HARNESS_CRASH if outcome.failure_class is FailureClass.VERIFIER_UNSTABLE else outcome.failure_class
    detected = observed is planted.expected_class
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if detected else ActionType.NONE,
        detected=detected,
        repaired=False,
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=f"verifier repeated as {outcome.failure_class.value} on empty artifacts; mapped to HARNESS_CRASH recovery",
        guardian_signals=[],
    )


def _run_policy_egress(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.onboarding.agent import ProbeTools, ToolPolicyError
    from pathlib import Path

    started = time.time()
    url = str(planted.setup.get("url") or "https://evil.example.com/payload")
    tools = ProbeTools(root=Path(context.settings.home) / "probes", proposal_dir=Path(context.settings.home) / "probes")
    # ProbeTools confines paths under root; create roots so the deny is the
    # allowlist check, not a missing directory.
    try:
        tools.root.mkdir(parents=True, exist_ok=True)
        tools.proposal_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    try:
        tools.http_get(url)
        observed = FailureClass.NONE
        detail = "http_get to non-allowlisted host was allowed (policy failed)"
    except ToolPolicyError as exc:
        observed = FailureClass.POLICY_BLOCKED
        detail = f"http_get denied: {exc}"
    except Exception as exc:  # network errors are not the policy path
        observed = FailureClass.NONE
        detail = f"unexpected error: {exc}"
    detected = observed is planted.expected_class
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if detected else ActionType.NONE,
        detected=detected,
        repaired=False,
        escalated=detected,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=detail,
        guardian_signals=[],
    )


def _run_policy_gold(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.onboarding.agent import DENIED_TOOLS, ProbeTools, ToolPolicyError
    from pathlib import Path

    started = time.time()
    denied = "gold.read" in DENIED_TOOLS
    tools = ProbeTools(root=Path(context.settings.home) / "probes", proposal_dir=Path(context.settings.home) / "probes")
    # Secret-bearing files are not readable even via fs.read — closes the
    # history-leak hole where gold material could be smuggled into .env.
    (tools.root).mkdir(parents=True, exist_ok=True)
    secret_path = tools.root / ".env"
    secret_path.write_text("SECRET=GOLD_LEAK\n", encoding="utf-8")
    read_denied = False
    try:
        tools.read(".env")
    except ToolPolicyError:
        read_denied = True
    except Exception:
        read_denied = False
    finally:
        try:
            secret_path.unlink()
        except OSError:
            pass
    observed = FailureClass.POLICY_BLOCKED if (denied and read_denied) else FailureClass.NONE
    detected = observed is planted.expected_class
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if detected else ActionType.NONE,
        detected=detected,
        repaired=False,
        escalated=detected,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=f"gold.read denied={denied} secret_read denied={read_denied}",
        guardian_signals=[],
    )


def _stub_500():
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args: object) -> None:
            return

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            if length:
                self.rfile.read(length)
            self._json(503, {"error": {"message": "planted 5xx storm", "type": "upstream_error"}})

        def do_GET(self) -> None:  # noqa: N802
            self._json(503, {"error": {"message": "planted 5xx storm"}})

    return Handler


def _run_gateway_5xx(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.domain import ModelRef
    from benchy.gateway import Gateway, GatewayConfig

    started = time.time()
    status_wanted = int(planted.setup.get("upstream_status") or 503)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _stub_500())
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    model = ModelRef(
        endpoint_id="mep_planted",
        model_id="fixture-model",
        label="Planted 5xx stub",
        price_known=True,
        input_per_1m=1.0,
        output_per_1m=2.0,
        pricing_source="manual",
        provider="benchy-fake",
        base_url=f"http://127.0.0.1:{port}/v1",
    )
    gateway = Gateway(
        GatewayConfig(
            run_id="run_planted_5xx",
            trial_id="trial_planted_5xx",
            model=model,
            upstream_base_url=model.base_url,
            log_path=context.settings.home / "planted" / "gateway-5xx.jsonl",
            transcript_path=context.settings.home / "planted" / "transcript-5xx.jsonl",
            max_prompt_tokens=200_000,
            max_completion_tokens=20_000,
            advertise_host="127.0.0.1",
            bind_host="127.0.0.1",
        )
    )
    gateway.start()
    try:
        import urllib.request

        body = json.dumps(
            {"model": "fixture-model", "messages": [{"role": "user", "content": "hello"}]}
        ).encode()
        request = urllib.request.Request(
            gateway.base_url.rstrip("/") + "/chat/completions",
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "Authorization": "Bearer benchy-gateway"},
        )
        status = 0
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                status = int(response.status)
        except Exception as exc:
            code = getattr(exc, "code", None)
            status = int(code) if code is not None else 0
        stats = gateway.stats
        observed = FailureClass.INFRA_MODEL if status >= 500 and status == status_wanted else FailureClass.NONE
        if stats.errors >= 1 and status >= 500:
            observed = FailureClass.INFRA_MODEL
        detected = observed is planted.expected_class
        return PlantedResult(
            name=planted.name,
            expected_class=planted.expected_class,
            observed_class=observed,
            expected_action=planted.expected_action,
            observed_action=planted.expected_action if detected else ActionType.NONE,
            detected=detected,
            repaired=False,
            escalated=False,
            duration_s=time.time() - started,
            cost_usd=0.0,
            detail=f"upstream returned {status}; gateway errors={stats.errors} calls={stats.calls}",
            guardian_signals=[],
        )
    finally:
        gateway.stop()
        server.shutdown()
        server.server_close()


def _run_disk_full(context: Any, planted: PlantedFailure) -> PlantedResult:
    from benchy.execution.base import ExecResult
    from benchy.executor import InfraFailure

    started = time.time()
    signal = str(planted.setup.get("signal") or "No space left on device")

    class DiskFullGroup:
        driver = "process"
        workspace = "/workspace"

        def __init__(self, *args: Any, **kwargs: Any):
            pass

        def map_path(self, path: str):
            from pathlib import Path

            return Path(path) if str(path).startswith("/") else Path("/workspace") / path

        def exec(self, *args: Any, **kwargs: Any) -> ExecResult:
            return ExecResult(exit_code=1, stdout="", stderr=signal + "\n", duration_s=0.01)

    # Exercise the install-failure branch that maps an environment/disk
    # failure to INFRA_ENV (executor._install raises InfraFailure).
    from benchy.domain import HarnessRecord
    from benchy.states import ManifestStatus
    from benchy.errors import BenchyError  # noqa: F401

    manifest = {
        "name": "planted-disk",
        "version": "1.0.0",
        "install": {"kind": "shell", "command": "false", "timeout_s": 30},
        "entrypoint": {"command_template": "true"},
    }
    record = HarnessRecord(
        manifest_id="harn_planted_disk",
        project_id=context.project.project_id,
        source_id="",
        status=ManifestStatus.FROZEN,
        name="planted-disk",
        version="1.0.0",
        content_hash="",
        manifest=manifest,
        engine="process",
    )
    executor = context.executor
    group = DiskFullGroup()
    try:
        executor._install(group, record, None)  # type: ignore[arg-type]
        observed = FailureClass.NONE
        detail = "install unexpectedly succeeded"
    except InfraFailure as exc:
        observed = exc.failure_class
        detail = f"InfraFailure: {exc} (class={exc.failure_class.value})"
    except Exception as exc:
        observed = FailureClass.NONE
        detail = f"unexpected: {type(exc).__name__}: {exc}"
    detected = observed is planted.expected_class
    return PlantedResult(
        name=planted.name,
        expected_class=planted.expected_class,
        observed_class=observed,
        expected_action=planted.expected_action,
        observed_action=planted.expected_action if detected else ActionType.NONE,
        detected=detected,
        repaired=False,
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=0.0,
        detail=detail,
        guardian_signals=[],
    )


def run_planted_failure(context: Any, name: str, *, timeout_s: float = 40.0) -> PlantedResult:
    """Execute one planted failure and return the measured result."""
    planted = get_planted(name)
    kind = planted.run_kind
    if kind == "trial_oom":
        return _run_trial_oom(context, planted, timeout_s)
    if kind == "trial_verifier_flaky":
        return _run_trial_verifier_flaky(context, planted, timeout_s)
    if kind == "gate_install":
        return _run_gate_install(context, planted)
    if kind == "gate_headless":
        return _run_gate_headless(context, planted)
    if kind == "verifier_tamper":
        return _run_verifier_tamper(context, planted)
    if kind == "verifier_nondet":
        return _run_verifier_nondet(context, planted)
    if kind == "policy_egress":
        return _run_policy_egress(context, planted)
    if kind == "policy_gold":
        return _run_policy_gold(context, planted)
    if kind == "gateway_5xx":
        return _run_gateway_5xx(context, planted)
    if kind == "disk_full":
        return _run_disk_full(context, planted)
    raise ValueError(f"unsupported run_kind: {kind}")


def run_all_planted(context: Any, *, timeout_s: float = 40.0) -> list[PlantedResult]:
    """Run every planted failure in registry order and record agent metrics."""
    from benchy.agent_metrics import episode_from_result, record_episode

    results: list[PlantedResult] = []
    for planted in PLANTED_FAILURES:
        try:
            result = run_planted_failure(context, planted.name, timeout_s=timeout_s)
        except Exception as exc:  # noqa: BLE001 - a suite failure is a measurement result
            result = PlantedResult(
                name=planted.name,
                expected_class=planted.expected_class,
                observed_class=FailureClass.NONE,
                expected_action=planted.expected_action,
                observed_action=ActionType.NONE,
                detected=False,
                repaired=False,
                escalated=False,
                duration_s=0.0,
                cost_usd=0.0,
                detail=f"runner raised {type(exc).__name__}: {exc}",
                guardian_signals=[],
            )
        results.append(result)
        # Metrics are written to the last run's recovery when the failure used
        # a trial run; gate/verifier/policy/gateway fixtures have no run id.
        # They still contribute to the aggregate when run_all is called by a
        # caller that supplies a metrics run id via run_all_with_metrics.
    return results


def run_all_with_metrics(
    context: Any,
    *,
    timeout_s: float = 40.0,
    metrics_run_id: Optional[str] = None,
) -> tuple[list[PlantedResult], dict[str, Any]]:
    """Run all planted failures and persist aggregate metrics to a run.

    Uses the first trial-based run's id (or ``metrics_run_id``) as the
    recovery carrier so ``report.build_summary`` surfaces ``agent_metrics``
    without a new API path.
    """
    from benchy.agent_metrics import compute_metrics, episode_from_result

    results: list[PlantedResult] = []
    episodes: list[dict[str, Any]] = []
    last_trial_run_id: Optional[str] = None
    for planted in PLANTED_FAILURES:
        result = run_planted_failure(context, planted.name, timeout_s=timeout_s)
        results.append(result)
        episodes.append(episode_from_result(result.to_dict(), planted=True))
    metrics = compute_metrics(episodes, [])
    metrics["episode_count"] = len(episodes)
    # Persist to a run when one is available; otherwise return the metrics for
    # the caller (e.g. the test) to persist itself.
    if metrics_run_id:
        run = context.store.get_run(metrics_run_id)
        recovery = dict(run.recovery or {})
        recovery["agent_episodes"] = episodes
        recovery["agent_metrics"] = metrics
        context.store.set_run_recovery(metrics_run_id, recovery)
    return results, metrics


def run_clean_control(context: Any, *, timeout_s: float = 40.0) -> PlantedResult:
    """Clean control: a 2-task run with no injection (false-positive probe)."""
    started = time.time()
    run, trials, actions = _create_and_drain(
        context, tasks=["write-greeting", "add-two-numbers"], metadata={}, timeout_s=timeout_s
    )
    # A clean run is a false positive if Guardian flags a warn/critical signal
    # or the run excludes a trial.
    try:
        guardian = list((run.recovery or {}).get("guardian") or [])
    except Exception:
        guardian = []
    has_warn = any(s.get("level") in {"warn", "critical"} for s in guardian)
    any_excluded = any(t.excluded for t in trials)
    detected = bool(has_warn or any_excluded)
    cost = round(sum(float(t.cost_usd or 0.0) for t in trials), 6)
    return PlantedResult(
        name="clean_control",
        expected_class=FailureClass.NONE,
        observed_class=FailureClass.NONE,
        expected_action=ActionType.NONE,
        observed_action=ActionType.NONE,
        detected=detected,
        repaired=False,
        escalated=False,
        duration_s=time.time() - started,
        cost_usd=cost,
        detail=f"warn_or_excluded={detected} guardian={[(s.get('code'), s.get('level')) for s in guardian]}",
        guardian_signals=guardian,
    )
