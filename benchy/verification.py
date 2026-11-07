"""Isolated verification with repeats and denominator integrity.

The verifier never runs in the agent's workspace. It receives a fresh group, the
declared artifacts/patch, and gold verifier material that is restored after the
patch is applied. Repeats run on the same artifacts; disagreement is an
exclusion (`VERIFIER_UNSTABLE`), never a model failure.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from benchy.config import Settings
from benchy.domain import TaskDef
from benchy.execution.factory import GroupManager
from benchy.hashing import now
from benchy.states import FailureClass, Verdict
from benchy.store import Store


@dataclass
class RepeatResult:
    repeat: int
    verdict: Verdict
    exit_code: int
    output: str
    duration_s: float
    command: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "repeat": self.repeat,
            "verdict": self.verdict.value,
            "exit_code": self.exit_code,
            "output": self.output[-20000:],
            "duration_s": round(self.duration_s, 3),
            "command": self.command,
            "detail": self.detail,
        }


@dataclass
class VerificationOutcome:
    verdict: Optional[Verdict]
    failure_class: FailureClass
    excluded: bool
    confidence: str
    repeats: list[RepeatResult]
    tampered: list[str] = field(default_factory=list)
    environment_digest: str = ""
    detail: str = ""

    @property
    def agreement(self) -> str:
        return self.confidence

    def to_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.value if self.verdict else None,
            "failure_class": self.failure_class.value,
            "excluded": self.excluded,
            "confidence": self.confidence,
            "agreement": self.confidence,
            "repeats": [r.to_dict() for r in self.repeats],
            "tampered": list(self.tampered),
            "environment_digest": self.environment_digest,
            "detail": self.detail,
        }


def _parse_verdict_file(text: str) -> Optional[Verdict]:
    value = text.strip().lower()
    if value in {"1", "1.0", "true", "pass", "passed", "ok", "success"}:
        return Verdict.PASS
    if value in {"0", "0.0", "false", "fail", "failed", "error"}:
        return Verdict.FAIL
    try:
        number = float(value.splitlines()[0])
        return Verdict.PASS if number > 0 else Verdict.FAIL
    except (ValueError, IndexError):
        return None


class VerificationService:
    def __init__(self, settings: Settings, store: Store, groups: GroupManager):
        self.settings = settings
        self.store = store
        self.groups = groups

    def run(
        self,
        *,
        run_id: str,
        trial_id: str,
        task: TaskDef,
        secrets: dict[str, Any],
        patch: str = "",
        artifacts: Optional[dict[str, str]] = None,
        repeats: int = 2,
        manifest_hash: str = "",
        flaky_sequence: Optional[list[str]] = None,
        timeout_s: int | None = None,
    ) -> VerificationOutcome:
        artifacts = artifacts or {}
        verification = task.verification or {}
        mode = str(verification.get("mode") or task.verifier_mode)
        command = str(verification.get("command") or verification.get("verify_command") or "true")
        timeout = int(timeout_s or verification.get("timeout_s") or 300)
        verifier_files = {
            str(k): str(v) for k, v in (secrets.get("verifier_files") or {}).items()
        }
        baseline_files = {
            str(k): str(v) for k, v in (task.environment.get("files") or {}).items()
        }
        environment_digest = ""
        results: list[RepeatResult] = []
        tampered: list[str] = []

        for index in range(1, max(1, repeats) + 1):
            group = self.groups.create(
                run_id=run_id,
                trial_id=trial_id,
                purpose=f"verifier-{index}",
                recipe_id=f"verify-{task.task_id}-{index}",
                environment={
                    "base_image": task.environment.get("base_image") or "python:3.12-slim",
                    "workdir": task.environment.get("workdir") or "/workspace",
                },
                resources={
                    "cpus": task.resources.get("cpus", 1.0),
                    "memory_mb": task.resources.get("memory_mb", 512),
                    "timeout_s": timeout,
                },
                seed_files=baseline_files,
            )
            started = time.time()
            try:
                if mode == "patch" and patch:
                    if self.groups.driver == "docker":
                        try:
                            group.apply_patch(patch)
                        except Exception as exc:
                            results.append(
                                RepeatResult(
                                    repeat=index,
                                    verdict=Verdict.ERROR,
                                    exit_code=1,
                                    output=f"patch apply failed: {exc}",
                                    duration_s=time.time() - started,
                                    command="<apply patch>",
                                )
                            )
                            continue
                    else:
                        try:
                            group.apply_patch(patch)
                        except Exception as exc:
                            results.append(
                                RepeatResult(
                                    repeat=index,
                                    verdict=Verdict.ERROR,
                                    exit_code=1,
                                    output=f"patch apply failed: {exc}",
                                    duration_s=time.time() - started,
                                    command="<apply patch>",
                                )
                            )
                            continue
                elif mode == "artifact":
                    for relative, content in artifacts.items():
                        if content is not None:
                            group.put_text(relative, content)
                # Gold/verifier material is written AFTER the agent patch so a
                # tampered workspace cannot influence grading.
                for relative, content in verifier_files.items():
                    group.put_text(relative, content)
                # Tamper forensics: compare agent-visible baseline to what the
                # verifier was given is the executor's job; here we record files
                # that overlap protected material and were changed.
                for path in verifier_files:
                    if path in baseline_files and path in artifacts:
                        tampered.append(path)

                try:
                    result = group.exec(
                        command,
                        cwd=group.workspace,
                        timeout=timeout,
                        env={},
                        stdin_closed=True,
                    )
                    output = result.stdout + (("\n" + result.stderr) if result.stderr else "")
                    exit_code = result.exit_code
                except Exception as exc:  # timeout/OOM/destroyed
                    output = f"verifier execution failed: {exc}"
                    exit_code = 124
                verdict_file = verification.get("verdict_file") or verification.get("reward_file")
                verdict: Optional[Verdict] = None
                if verdict_file:
                    try:
                        if group.exists(str(verdict_file)):
                            verdict = _parse_verdict_file(group.get_text(str(verdict_file)))
                    except Exception:
                        verdict = None
                if verdict is None:
                    verdict = Verdict.PASS if exit_code == 0 else Verdict.FAIL
                if flaky_sequence:
                    override = flaky_sequence[(index - 1) % len(flaky_sequence)]
                    verdict = Verdict(override)
                    output += f"\n[planted verifier instability: repeat {index} -> {override}]"
                results.append(
                    RepeatResult(
                        repeat=index,
                        verdict=verdict,
                        exit_code=exit_code,
                        output=output,
                        duration_s=time.time() - started,
                        command=command,
                        detail=f"mode={mode}",
                    )
                )
                if index == 1 and hasattr(group, "tree_hash"):
                    try:
                        environment_digest = group.tree_hash()
                    except Exception:
                        environment_digest = ""
            finally:
                self.groups.destroy(group)

        verdicts = [result.verdict for result in results]
        passes = sum(1 for verdict in verdicts if verdict is Verdict.PASS)
        fails = sum(1 for verdict in verdicts if verdict is Verdict.FAIL)
        errors = sum(1 for verdict in verdicts if verdict is Verdict.ERROR)
        confidence = f"{passes}/{len(verdicts)} PASS"
        if len(set(verdicts)) > 1:
            return VerificationOutcome(
                verdict=None,
                failure_class=FailureClass.VERIFIER_UNSTABLE,
                excluded=True,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
                detail="verifier repeats disagree on identical artifacts",
            )
        if verdicts and all(v is Verdict.PASS for v in verdicts):
            return VerificationOutcome(
                verdict=Verdict.PASS,
                failure_class=FailureClass.NONE,
                excluded=False,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
            )
        if verdicts and all(v is Verdict.FAIL for v in verdicts):
            return VerificationOutcome(
                verdict=Verdict.FAIL,
                failure_class=FailureClass.MODEL_FAIL,
                excluded=False,
                confidence=confidence,
                repeats=results,
                tampered=tampered,
                environment_digest=environment_digest,
                detail="verifier failed reproducibly",
            )
        return VerificationOutcome(
            verdict=None,
            failure_class=FailureClass.INFRA_ENV,
            excluded=True,
            confidence=confidence,
            repeats=results,
            tampered=tampered,
            environment_digest=environment_digest,
            detail="verifier could not produce a judgement",
        )
