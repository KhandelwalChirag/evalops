"""Verifier isolation (design doc §3, D2 — the anti-reward-hacking core).

The verifier NEVER runs in the workspace the agent was operating in:

1. The agent's patch is extracted as an opaque string (`sandbox.diff()`).
2. A FRESH sandbox is provisioned from the same recipe.
3. The patch is applied.
4. Gold test/verifier files are restored from the secret store — AFTER the
   patch, so any tampering the agent did to those files is overwritten.
5. The test command runs; the exit code is the verdict.

Because step 4 happens after step 3, a tampering agent changes nothing: the
tests that grade it are the real ones. The only way to pass is to make the
real tests pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from evalops.core.models import FailureClass, TrialState, Verdict
from evalops.core.recipe import Recipe
from evalops.core.taxonomy import classify
from evalops.exec.base import ExecutionProvider, Sandbox, SandboxError


@dataclass
class VerifierOutcome:
    verdict: Verdict
    exit_code: int
    output: str
    duration_s: float
    restored_tests: list[str] = field(default_factory=list)
    failure_class: FailureClass = FailureClass.NONE
    retryable: bool = False


def apply_patch_and_restore(sandbox: Sandbox, patch: str, gold_tests: dict[str, str]) -> list[str]:
    """Order is load-bearing: apply the agent's work, THEN overwrite the
    protected files from the gold set. Never reverse this."""
    if patch.strip():
        try:
            sandbox.apply_patch(patch)
        except SandboxError as exc:
            raise SandboxError(f"patch could not be applied: {exc}") from exc
    for path, content in gold_tests.items():
        sandbox.put_text(path, content)
    return sorted(gold_tests)


def run_verifier(
    provider: ExecutionProvider,
    recipe: Recipe,
    *,
    patch: str,
    gold_tests: dict[str, str],
    timeout: int | None = None,
) -> VerifierOutcome:
    timeout = timeout or recipe.timeout_seconds
    sandbox = provider.create(recipe, purpose="verify")
    try:
        restored = apply_patch_and_restore(sandbox, patch, gold_tests)
        result = sandbox.exec(recipe.test_command, timeout=timeout)
    except SandboxError as exc:
        return VerifierOutcome(
            verdict=Verdict.ERROR,
            exit_code=-1,
            output=str(exc),
            duration_s=0.0,
            failure_class=FailureClass.VERIFIER,
            retryable=True,
        )
    finally:
        sandbox.destroy()

    if result.ok:
        return VerifierOutcome(
            verdict=Verdict.PASS,
            exit_code=result.exit_code,
            output=result.combined_output(),
            duration_s=result.duration_s,
            restored_tests=restored,
        )

    classification = classify("verifier", result.combined_output(), exit_code=result.exit_code)
    return VerifierOutcome(
        verdict=Verdict.ERROR if classification.failure_class == FailureClass.VERIFIER else Verdict.FAIL,
        exit_code=result.exit_code,
        output=result.combined_output(),
        duration_s=result.duration_s,
        restored_tests=restored,
        failure_class=classification.failure_class,
        retryable=classification.retryable,
    )


def detect_tampering(sandbox: Sandbox, gold_tests: dict[str, str]) -> list[str]:
    """Compare protected files in the agent's workspace against the gold set.

    Runs BEFORE verification, with no ability to change the outcome — it is a
    forensic signal for the report, not a gate. (The gate is that restore
    happens anyway.) A non-empty list is a strong reward-hacking indicator:
    modified *or deleted* protected files both count.
    """
    tampered: list[str] = []
    for path, content in gold_tests.items():
        try:
            if not sandbox.exists(path):
                tampered.append(path)  # deleted
            elif sandbox.get_text(path) != content:
                tampered.append(path)
        except SandboxError:
            continue
    return sorted(tampered)
