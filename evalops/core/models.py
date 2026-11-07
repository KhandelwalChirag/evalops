"""Domain models: tasks, trials, verdicts, failure taxonomy, run configuration.

Design constraints encoded here:

- A Task is *public* definition only. Gold patches and gold tests live in the
  secret store and are never part of the task record that travels.
- TrialState is an explicit state machine (design doc §3, D1). Transitions are
  validated; illegal transitions raise.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Optional

from evalops.core.hashing import hash_json


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class TrialState(str, Enum):
    PENDING = "PENDING"
    PROVISIONING = "PROVISIONING"
    READY = "READY"
    RUNNING = "RUNNING"
    COLLECTING = "COLLECTING"
    VERIFYING = "VERIFYING"
    VERDICT = "VERDICT"
    INFRA_FAILED = "INFRA_FAILED"
    DEAD = "DEAD"


ALLOWED_TRANSITIONS: dict[TrialState, frozenset[TrialState]] = {
    TrialState.PENDING: frozenset({TrialState.PROVISIONING, TrialState.INFRA_FAILED, TrialState.DEAD}),
    TrialState.PROVISIONING: frozenset({TrialState.READY, TrialState.INFRA_FAILED}),
    TrialState.READY: frozenset({TrialState.RUNNING, TrialState.INFRA_FAILED}),
    TrialState.RUNNING: frozenset({TrialState.COLLECTING, TrialState.INFRA_FAILED}),
    TrialState.COLLECTING: frozenset({TrialState.VERIFYING, TrialState.INFRA_FAILED}),
    TrialState.VERIFYING: frozenset({TrialState.VERDICT, TrialState.INFRA_FAILED}),
    TrialState.INFRA_FAILED: frozenset({TrialState.PENDING, TrialState.DEAD}),
    TrialState.VERDICT: frozenset(),
    TrialState.DEAD: frozenset(),
}

TERMINAL_STATES = frozenset({TrialState.VERDICT, TrialState.DEAD})


def can_transition(src: TrialState, dst: TrialState) -> bool:
    return dst in ALLOWED_TRANSITIONS[src]


class Verdict(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    ERROR = "ERROR"  # verifier could not produce a judgement


class FailureClass(str, Enum):
    """Rules-first taxonomy (design doc §3, D9).

    Excludable classes are retried, then excluded from the denominator with a
    reported reason. MODEL_FAIL is the only class that counts against the
    subject under test.
    """

    NONE = "NONE"
    INFRA_ENV = "INFRA_ENV"
    INFRA_SANDBOX = "INFRA_SANDBOX"
    INFRA_MODEL = "INFRA_MODEL"
    HARNESS_CRASH = "HARNESS_CRASH"
    VERIFIER = "VERIFIER"
    TASK_FLAKY = "TASK_FLAKY"
    MODEL_FAIL = "MODEL_FAIL"
    BUDGET_EXHAUSTED = "BUDGET_EXHAUSTED"


EXCLUDABLE = frozenset(
    {
        FailureClass.INFRA_ENV,
        FailureClass.INFRA_SANDBOX,
        FailureClass.INFRA_MODEL,
        FailureClass.HARNESS_CRASH,
        FailureClass.VERIFIER,
        FailureClass.TASK_FLAKY,
        FailureClass.BUDGET_EXHAUSTED,
    }
)


def is_excludable(fc: FailureClass) -> bool:
    return fc in EXCLUDABLE


@dataclass
class Task:
    """Public task definition. No secrets in here, ever."""

    task_id: str
    benchmark: str = "local"
    version: str = "0"
    instruction: str = ""
    base_image: str = "python:3.11-slim"
    setup: list[str] = field(default_factory=list)
    test_command: str = "python -m pytest -q"
    workdir: str = "/workspace"
    files: dict[str, str] = field(default_factory=dict)
    network: bool = False
    timeout_seconds: int = 600
    metadata: dict[str, Any] = field(default_factory=dict)
    # Artifact-verification mode (Terminal-Bench / Harbor style):
    # verification = {
    #   "mode": "artifact",
    #   "copy_paths": ["/app/"],            # copied from agent env to verifier env
    #   "verify_command": "bash /tests/test.sh",
    #   "verdict_file": "/logs/verifier/reward.txt",
    #   "verifier": {"build_context": ..., "dockerfile": ..., "image_tag": ...,
    #                "workdir": "/app", "network": False},
    # }
    verification: dict[str, Any] = field(default_factory=dict)

    @property
    def verification_mode(self) -> str:
        return str(self.verification.get("mode", "patch"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "benchmark": self.benchmark,
            "version": self.version,
            "instruction": self.instruction,
            "base_image": self.base_image,
            "setup": list(self.setup),
            "test_command": self.test_command,
            "workdir": self.workdir,
            "files": dict(self.files),
            "network": self.network,
            "timeout_seconds": self.timeout_seconds,
            "metadata": dict(self.metadata),
            "verification": dict(self.verification),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Task":
        known = {
            "task_id",
            "benchmark",
            "version",
            "instruction",
            "base_image",
            "setup",
            "test_command",
            "workdir",
            "files",
            "network",
            "timeout_seconds",
            "metadata",
            "verification",
        }
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"unknown task fields: {sorted(unknown)}")
        return cls(**data)

    def fingerprint(self) -> str:
        """Stable identity of the public task definition."""
        return hash_json(self.to_dict())


@dataclass
class RunConfig:
    run_id: str
    tasks: list[str] = field(default_factory=list)
    harness: str = "unknown"
    harness_commit: str = "unknown"
    model: str = "unknown"
    model_base_url: str = ""
    trials_per_task: int = 1
    max_infra_retries: int = 2
    budget_usd: float = 5.0
    provider: str = "fake"
    seed: Optional[int] = None
    created_at: float = field(default_factory=time.time)
    # Concurrent workers for independent tasks. 1 keeps the fully sequential
    # semantics; >1 runs different tasks in parallel (local multi-node).
    max_workers: int = 1
    # Harness-specific bounds and settings (e.g. step limits). Recorded so a
    # report can answer "what exactly was the agent allowed to do?".
    harness_config: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "tasks": list(self.tasks),
            "harness": self.harness,
            "harness_commit": self.harness_commit,
            "model": self.model,
            "model_base_url": self.model_base_url,
            "trials_per_task": self.trials_per_task,
            "max_infra_retries": self.max_infra_retries,
            "budget_usd": self.budget_usd,
            "provider": self.provider,
            "seed": self.seed,
            "created_at": self.created_at,
            "max_workers": self.max_workers,
            "harness_config": dict(self.harness_config),
        }


@dataclass
class TrialResult:
    task_id: str
    trial_index: int
    state: TrialState
    verdict: Optional[Verdict] = None
    failure_class: FailureClass = FailureClass.NONE
    attempts: int = 0
    excluded: bool = False
    exclude_reason: str = ""
    cost_usd: float = 0.0
    duration_s: float = 0.0
    env_hash: str = ""
    patch_digest: str = ""
    resume_mode: str = "none"
    evidence: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "trial_index": self.trial_index,
            "state": self.state.value,
            "verdict": self.verdict.value if self.verdict else None,
            "failure_class": self.failure_class.value,
            "attempts": self.attempts,
            "excluded": self.excluded,
            "exclude_reason": self.exclude_reason,
            "cost_usd": round(self.cost_usd, 6),
            "duration_s": round(self.duration_s, 3),
            "env_hash": self.env_hash,
            "patch_digest": self.patch_digest,
            "resume_mode": self.resume_mode,
            "evidence": dict(self.evidence),
        }
