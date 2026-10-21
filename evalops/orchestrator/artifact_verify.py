"""Artifact verification (Terminal-Bench / Harbor "separate verifier" mode).

Unlike patch verification, the verifier does not grade a diff. It sees the
agent's declared *artifacts* copied into a fresh verifier image built from
`tests/Dockerfile`, then runs `tests/test.sh`, which writes its verdict to
`/logs/verifier/reward.txt`.

This mirrors Harbor's mechanics exactly (docs/SEPARATE_VERIFIER_CONVERSION.md):
- declared artifacts land at the same absolute path in the verifier container
- the verifier image owns /tests/*
- /logs/verifier is where the reward is written
- the agent container is stopped before the verifier container starts
"""

from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from evalops.core.models import FailureClass, Task, Verdict
from evalops.core.recipe import Recipe
from evalops.exec.base import ExecutionProvider, SandboxError

PASS_VALUES = {"1", "1.0", "1.00", "true", "pass", "passed"}
FAIL_VALUES = {"0", "0.0", "0.00", "false", "fail", "failed", ""}


@dataclass
class ArtifactOutcome:
    verdict: Verdict
    output: str
    verdict_text: str
    duration_s: float
    copied: list[str] = field(default_factory=list)
    failure_class: FailureClass = FailureClass.NONE
    retryable: bool = False
    evidence_files: dict[str, str] = field(default_factory=dict)


def agent_recipe_for(task: Task, *, adapter: str = "oracle") -> Recipe:
    """Recipe for the agent environment. Artifact-mode tasks may carry an image
    build spec; patch-mode tasks use a plain base image."""
    build = (task.verification.get("agent") or {})
    return Recipe(
        recipe_id=f"{task.task_id}-agent",
        base_image=task.base_image,
        setup=list(task.setup),
        test_command=task.test_command,
        workdir=task.workdir,
        network=task.network,
        timeout_seconds=task.timeout_seconds,
        adapter=adapter,
        metadata={"task_id": task.task_id, "role": "agent"},
        build_context=build.get("build_context"),
        dockerfile=build.get("dockerfile"),
        image_tag=build.get("image_tag"),
        manage_git=task.verification_mode != "artifact",
        resources=dict(build.get("resources") or {}),
    )


def verifier_recipe_for(task: Task) -> Recipe:
    verifier = task.verification.get("verifier") or {}
    return Recipe(
        recipe_id=f"{task.task_id}-verifier",
        base_image=verifier.get("base_image", task.base_image),
        setup=[],
        test_command=task.verification.get("verify_command", ""),
        workdir=verifier.get("workdir", task.workdir),
        network=bool(verifier.get("network", False)),
        timeout_seconds=int(
            verifier.get("timeout_seconds", task.verification.get("timeout_seconds", 900))
        ),
        metadata={
            "task_id": task.task_id,
            "role": "verifier",
            # Test-only seam for the fake provider; Docker ignores it.
            "baseline_files": dict(verifier.get("baseline_files", {}) or {}),
        },
        build_context=verifier.get("build_context"),
        dockerfile=verifier.get("dockerfile"),
        image_tag=verifier.get("image_tag"),
        manage_git=False,
        resources=dict(verifier.get("resources") or {}),
    )


def _parse_reward(text: str) -> tuple[Verdict, str]:
    token = text.strip().lower()
    first = token.split()[0] if token.split() else ""
    if token in PASS_VALUES or first in PASS_VALUES:
        return Verdict.PASS, token
    if token in FAIL_VALUES or first in FAIL_VALUES:
        return Verdict.FAIL, token
    return Verdict.ERROR, token


def run_artifact_verifier(
    provider: ExecutionProvider,
    task: Task,
    agent_sandbox,
    *,
    timeout: int | None = None,
) -> ArtifactOutcome:
    copy_paths = list(task.verification.get("copy_paths") or [])
    verify_command = task.verification.get("verify_command") or ""
    verdict_file = task.verification.get("verdict_file") or ""
    if not copy_paths:
        raise ValueError(f"{task.task_id}: artifact verification requires copy_paths")
    if not verify_command:
        raise ValueError(f"{task.task_id}: artifact verification requires verify_command")

    timeout = timeout or int(task.verification.get("timeout_seconds", 900))
    staging = Path(tempfile.mkdtemp(prefix="evalops-artifacts-"))
    verifier = None
    try:
        copied: list[str] = []
        for path in copy_paths:
            copied.extend(agent_sandbox.copy_out(path, str(staging)))

        verifier = provider.create(verifier_recipe_for(task), purpose="verify")
        verifier.exec("mkdir -p /logs/verifier", timeout=60)

        staged_any = False
        for path in copy_paths:
            staged = staging / path.strip("/")
            if staged.exists():
                verifier.copy_in(path, str(staged))
                staged_any = True
        if not staged_any:
            # The agent had the run and produced none of the declared artifacts.
            # That is a legitimate failure (reward 0). Infrastructure failures
            # surface earlier as SandboxError from copy_out, which is retryable.
            return ArtifactOutcome(
                verdict=Verdict.FAIL,
                output="no declared artifacts were produced by the agent",
                verdict_text="0",
                duration_s=0.0,
                copied=[],
                failure_class=FailureClass.MODEL_FAIL,
                retryable=False,
                evidence_files={},
            )

        result = verifier.exec(verify_command, timeout=timeout)

        verdict_text = ""
        if verdict_file and verifier.exists(verdict_file):
            verdict_text = verifier.get_text(verdict_file)
            verdict, normalized = _parse_reward(verdict_text)
        else:
            # No reward file configured/present: the verifier's exit status is
            # the verdict. (Terminal-Bench tasks always write a reward file.)
            verdict = Verdict.PASS if result.ok else Verdict.FAIL
            normalized = ""

        evidence: dict[str, str] = {}
        if verifier.exists("/logs/verifier"):
            logs_dir = staging / "verifier-logs"
            try:
                verifier.copy_out("/logs/verifier", str(logs_dir))
                base = logs_dir / "logs" / "verifier"
                if base.exists():
                    for file in sorted(base.rglob("*")):
                        if file.is_file():
                            evidence[file.name] = file.read_text(encoding="utf-8", errors="replace")
            except SandboxError:
                pass

        failure_class = FailureClass.NONE if verdict == Verdict.PASS else FailureClass.MODEL_FAIL
        if verdict == Verdict.ERROR:
            failure_class = FailureClass.VERIFIER
        return ArtifactOutcome(
            verdict=verdict,
            output=result.combined_output(),
            verdict_text=normalized,
            duration_s=result.duration_s,
            copied=copied,
            failure_class=failure_class,
            retryable=(verdict == Verdict.ERROR),
            evidence_files=evidence,
        )
    except SandboxError as exc:
        return ArtifactOutcome(
            verdict=Verdict.ERROR,
            output=str(exc),
            verdict_text="",
            duration_s=0.0,
            failure_class=FailureClass.VERIFIER,
            retryable=True,
        )
    finally:
        if verifier:
            verifier.destroy()
        shutil.rmtree(staging, ignore_errors=True)
