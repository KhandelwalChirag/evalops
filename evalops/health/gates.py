"""Task health gates (design doc §3, §7 S1–S2).

Run BEFORE any agent tokens are spent. The gates are deterministic and have no
agent in the loop:

- `reproducible_env`     — two fresh builds produce the same tree hash (§7 S2)
- `deterministic_baseline` — the test command behaves consistently on the
  untouched environment
- `gold_passes`          — the gold solution passes the verifier, N times
- `empty_fails`          — an untouched environment fails the verifier

If `gold_passes` or `empty_fails` fail, the task is broken and no agent run can
produce a meaningful result on it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from evalops.core.models import FailureClass, Task, Verdict
from evalops.core.recipe import Recipe
from evalops.core.secretstore import SecretStore
from evalops.core.taxonomy import classify
from evalops.exec.base import ExecutionProvider, SandboxError
from evalops.orchestrator.artifact_verify import run_artifact_verifier
from evalops.orchestrator.verify import apply_patch_and_restore


@dataclass
class GateResult:
    name: str
    ok: bool
    detail: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class TaskHealthReport:
    task_id: str
    ok: bool
    gates: list[GateResult]
    env_hashes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "ok": self.ok,
            "env_hashes": self.env_hashes,
            "gates": [{"name": g.name, "ok": g.ok, "detail": g.detail, "data": g.data} for g in self.gates],
        }

    def render(self) -> str:
        lines = [f"task health: {self.task_id} — {'OK' if self.ok else 'BROKEN'}"]
        for gate in self.gates:
            lines.append(f"  [{'ok' if gate.ok else 'FAIL'}] {gate.name}: {gate.detail}")
        return "\n".join(lines)


def run_task_health(
    provider: ExecutionProvider,
    task: Task,
    recipe: Recipe,
    secrets: SecretStore,
    *,
    gold_runs: int = 2,
    on_event: Optional[Callable[[str, dict], None]] = None,
) -> TaskHealthReport:
    if not secrets.has_gold(task.task_id):
        raise ValueError(
            f"task health requires gold data for {task.task_id!r}; "
            f"call secrets.put_gold(...) or put_gold_script(...) first"
        )
    if task.verification_mode == "artifact":
        return _artifact_health(provider, task, recipe, secrets, gold_runs=gold_runs, on_event=on_event)

    gold_patch = secrets.get_gold_patch(task.task_id)
    gold_tests = secrets.get_gold_tests(task.task_id)

    def emit(kind: str, data: dict) -> None:
        if on_event:
            on_event(kind, data)

    gates: list[GateResult] = []
    env_hashes: list[str] = []

    # --- gate 1: reproducible environment -----------------------------------
    hashes: list[str] = []
    for _ in range(2):
        try:
            sandbox = provider.create(recipe, purpose="gate")
        except SandboxError as exc:
            gates.append(GateResult("reproducible_env", False, f"provision failed: {exc}"))
            raise
        try:
            hashes.append(sandbox.tree_hash())
        finally:
            sandbox.destroy()
    env_hashes = hashes
    reproducible = len(hashes) == 2 and hashes[0] == hashes[1]
    gates.append(
        GateResult(
            "reproducible_env",
            reproducible,
            "identical tree hashes" if reproducible else f"tree hashes differ: {hashes[0][:12]}… vs {hashes[1][:12]}…",
            {"hashes": hashes},
        )
    )

    # --- gate 2: deterministic baseline -------------------------------------
    baseline_codes: list[int] = []
    for _ in range(2):
        sandbox = provider.create(recipe, purpose="gate")
        try:
            result = sandbox.exec(recipe.test_command, timeout=recipe.timeout_seconds)
            baseline_codes.append(result.exit_code)
        finally:
            sandbox.destroy()
    baseline_ok = len(set(baseline_codes)) == 1
    gates.append(
        GateResult(
            "deterministic_baseline",
            baseline_ok,
            f"baseline exit codes: {baseline_codes}",
            {"exit_codes": baseline_codes},
        )
    )

    # --- gate 3: gold passes (N runs, flakiness sample) ----------------------
    gold_codes: list[int] = []
    gold_outputs: list[str] = []
    for _ in range(max(1, gold_runs)):
        sandbox = provider.create(recipe, purpose="gate")
        try:
            apply_patch_and_restore(sandbox, gold_patch, gold_tests)
            result = sandbox.exec(recipe.test_command, timeout=recipe.timeout_seconds)
            gold_codes.append(result.exit_code)
            gold_outputs.append(result.combined_output()[:2000])
        except SandboxError as exc:
            gold_codes.append(-1)
            gold_outputs.append(str(exc))
        finally:
            sandbox.destroy()
    gold_ok = all(code == 0 for code in gold_codes) and bool(gold_codes)
    flakes = sum(1 for c in gold_codes if c != 0)
    gates.append(
        GateResult(
            "gold_passes",
            gold_ok,
            f"{len(gold_codes)} run(s), {flakes} failure(s)",
            {"exit_codes": gold_codes, "sample_output": gold_outputs[-1][:800] if gold_outputs else ""},
        )
    )

    # --- gate 4: empty fails --------------------------------------------------
    sandbox = provider.create(recipe, purpose="gate")
    try:
        result = sandbox.exec(recipe.test_command, timeout=recipe.timeout_seconds)
    finally:
        sandbox.destroy()
    classification = classify("verifier", result.combined_output(), exit_code=result.exit_code)
    empty_ok = result.exit_code != 0 and classification.failure_class != FailureClass.VERIFIER
    if result.exit_code == 0:
        detail = "baseline passes without any work — task cannot distinguish solve from no-op"
    elif classification.failure_class == FailureClass.VERIFIER:
        detail = f"baseline cannot run the verifier: {classification.reason}"
    else:
        detail = f"baseline fails as expected (exit {result.exit_code})"
    gates.append(GateResult("empty_fails", empty_ok, detail, {"exit_code": result.exit_code}))

    report = TaskHealthReport(task_id=task.task_id, ok=all(g.ok for g in gates), gates=gates, env_hashes=env_hashes)
    emit("health.report", {"task_id": task.task_id, "ok": report.ok})
    return report


def _artifact_health(
    provider: ExecutionProvider,
    task: Task,
    recipe: Recipe,
    secrets: SecretStore,
    *,
    gold_runs: int,
    on_event: Optional[Callable[[str, dict], None]],
) -> TaskHealthReport:
    """Health gates for artifact-mode tasks (Terminal-Bench).

    The semantics match patch mode: reproducibility, a consistent baseline, the
    gold solution passing, and the untouched environment failing.
    """
    gold_files, gold_command = secrets.get_gold_script(task.task_id)

    def emit(kind: str, data: dict) -> None:
        if on_event:
            on_event(kind, data)

    def verify(sandbox) -> tuple[Verdict, str]:
        outcome = run_artifact_verifier(provider, task, sandbox)
        return outcome.verdict, outcome.output

    gates: list[GateResult] = []
    env_hashes: list[str] = []

    for _ in range(2):
        sandbox = provider.create(recipe, purpose="gate")
        try:
            env_hashes.append(sandbox.tree_hash())
        finally:
            sandbox.destroy()
    reproducible = len(env_hashes) == 2 and env_hashes[0] == env_hashes[1]
    gates.append(
        GateResult(
            "reproducible_env",
            reproducible,
            "identical tree hashes" if reproducible else "tree hashes differ",
            {"hashes": env_hashes},
        )
    )

    baseline_verdicts: list[str] = []
    baseline_outputs: list[str] = []
    for _ in range(2):
        sandbox = provider.create(recipe, purpose="gate")
        try:
            verdict, output = verify(sandbox)
            baseline_verdicts.append(verdict.value)
            baseline_outputs.append(output[:2000])
        finally:
            sandbox.destroy()
    baseline_ok = len(set(baseline_verdicts)) == 1
    gates.append(
        GateResult(
            "deterministic_baseline",
            baseline_ok,
            f"baseline verdicts: {baseline_verdicts}",
            {"verdicts": baseline_verdicts},
        )
    )

    gold_verdicts: list[str] = []
    gold_outputs: list[str] = []
    for _ in range(max(1, gold_runs)):
        sandbox = provider.create(recipe, purpose="gate")
        try:
            for path, content in gold_files.items():
                sandbox.put_text(path, content)
            if gold_command:
                applied = sandbox.exec(gold_command, timeout=recipe.timeout_seconds)
                if not applied.ok:
                    gold_verdicts.append("GOLD_COMMAND_FAILED")
                    gold_outputs.append(applied.combined_output()[:2000])
                    continue
            verdict, output = verify(sandbox)
            gold_verdicts.append(verdict.value)
            gold_outputs.append(output[:2000])
        finally:
            sandbox.destroy()
    gold_ok = bool(gold_verdicts) and all(v == Verdict.PASS.value for v in gold_verdicts)
    gates.append(
        GateResult(
            "gold_passes",
            gold_ok,
            f"{len(gold_verdicts)} run(s), verdicts: {gold_verdicts}",
            {"verdicts": gold_verdicts, "sample_output": gold_outputs[-1][:800] if gold_outputs else ""},
        )
    )

    sandbox = provider.create(recipe, purpose="gate")
    try:
        empty_verdict, empty_output = verify(sandbox)
    finally:
        sandbox.destroy()
    if empty_verdict == Verdict.FAIL:
        detail = "untouched environment fails as expected"
    elif empty_verdict == Verdict.PASS:
        detail = "untouched environment PASSES — task cannot distinguish solve from no-op"
    else:
        detail = "verifier could not judge the untouched environment"
    gates.append(
        GateResult(
            "empty_fails",
            empty_verdict == Verdict.FAIL,
            detail,
            {"verdict": empty_verdict.value, "sample_output": empty_output[:800]},
        )
    )

    report = TaskHealthReport(task_id=task.task_id, ok=all(g.ok for g in gates), gates=gates, env_hashes=env_hashes)
    emit("health.report", {"task_id": task.task_id, "ok": report.ok, "mode": "artifact"})
    return report
