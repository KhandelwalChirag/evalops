"""Execution provider interface."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Optional

from evalops.core.recipe import Recipe


@dataclass
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def combined_output(self) -> str:
        return f"{self.stdout}\n{self.stderr}".strip()


class SandboxError(RuntimeError):
    """Raised for execution-layer faults (provisioning, exec transport, patch)."""


class Sandbox(ABC):
    """A single isolated environment. Destroyed after use; never reused across
    trials or purposes (agent sandboxes and verifier sandboxes are distinct)."""

    sandbox_id: str

    @abstractmethod
    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult: ...

    @abstractmethod
    def put_text(self, path: str, content: str) -> None: ...

    @abstractmethod
    def get_text(self, path: str) -> str: ...

    @abstractmethod
    def exists(self, path: str) -> bool: ...

    @abstractmethod
    def tree_hash(self, path: Optional[str] = None) -> str:
        """Canonical fingerprint of the workspace file tree (design doc §7 S2)."""

    @abstractmethod
    def diff(self) -> str:
        """Opaque patch representing workspace changes since provisioning."""

    @abstractmethod
    def has_changes(self) -> bool:
        """True if the workspace differs from its provisioned baseline.

        Exists so callers never have to parse patches (they are opaque); this
        is the only supported way to ask "did anything change?".
        """

    @abstractmethod
    def apply_patch(self, patch: str) -> None: ...

    @abstractmethod
    def copy_out(self, path: str, host_dir: str) -> list[str]:
        """Copy an artifact path (file or directory) out of the sandbox to the
        host, preserving its path structure. Returns copied relative paths."""

    @abstractmethod
    def copy_in(self, path: str, host_path: str) -> None:
        """Copy a staged artifact from the host into the sandbox at `path`."""

    @abstractmethod
    def destroy(self) -> None: ...

    def __enter__(self) -> "Sandbox":
        return self

    def __exit__(self, *exc: object) -> None:
        self.destroy()


class ExecutionProvider(ABC):
    name: str

    @abstractmethod
    def create(
        self,
        recipe: Recipe,
        purpose: str,
        *,
        run_id: str = "",
        trial_id: str = "",
    ) -> Sandbox:
        """Provision a fresh sandbox. `purpose` is for labels/telemetry
        ("agent", "verify", "gate"). `run_id`/`trial_id` are optional labels
        used for orphan reconciliation; they never influence the measurement."""

    def startup_check(self) -> Optional[str]:
        """Return an error string if the provider is not usable, else None."""
        return None

    def reconcile(self, run_id: str) -> int:
        """Remove containers left behind by a previous process for this run.

        A clean provider is a no-op. Returns the number of containers removed.
        """
        return 0

    def gateway_bind_host(self) -> str:
        """Host interface a model gateway should bind to for this provider.

        Loopback is correct when the sandbox shares the host (fake/SSH). Docker
        containers need an address they can route to, which is not loopback.
        """
        return "127.0.0.1"
