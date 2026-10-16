"""Adapter interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from evalops.core.models import Task
from evalops.exec.base import Sandbox


@dataclass
class AdapterCapabilities:
    name: str
    version: str = "0"
    resume_mode: str = "none"  # "full" | "checkpoint_only" | "none"
    model_contract: str = "openai-compatible"
    needs_network: bool = False

    def __post_init__(self) -> None:
        if self.resume_mode not in {"full", "checkpoint_only", "none"}:
            raise ValueError(f"invalid resume_mode: {self.resume_mode}")


@dataclass
class AgentResult:
    exit_code: int
    duration_s: float = 0.0
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out


class HarnessAdapter(ABC):
    name: str = "adapter"

    @abstractmethod
    def capabilities(self) -> AdapterCapabilities: ...

    @abstractmethod
    def install(self, sandbox: Sandbox) -> None:
        """Install the harness inside a freshly provisioned sandbox."""

    @abstractmethod
    def run(
        self,
        sandbox: Sandbox,
        task: Task,
        *,
        model: str,
        model_base_url: str,
        api_key: str = "",
        timeout: int = 900,
    ) -> AgentResult:
        """Drive the harness headlessly for one task.

        The adapter must route all model traffic through `model_base_url`
        (the per-trial gateway). The patch produced by the run is collected
        afterwards by the platform via `sandbox.diff()` — the adapter does not
        report or grade it.
        """
