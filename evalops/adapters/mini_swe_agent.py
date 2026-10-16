"""mini-swe-agent adapter.

The simplest real harness (the SWE-bench authors' minimal agent): a bash-only
loop that works with any tool-calling model. It is the recommended first real
adapter because it exercises the full pipeline with minimal integration
surface.

IMPORTANT: verify the CLI invocation against the installed version's docs —
the command template is a field precisely so you can correct it without
touching anything else. The adapter contract (install → run → platform
collects the patch) is the stable part.
"""

from __future__ import annotations

import shlex
import time

from evalops.adapters.base import AdapterCapabilities, AgentResult, HarnessAdapter
from evalops.core.models import Task
from evalops.exec.base import Sandbox


class MiniSweAgentAdapter(HarnessAdapter):
    name = "mini-swe-agent"

    def __init__(
        self,
        package: str = "mini-swe-agent",
        command_template: str = "mini -t {instruction} -m {model} -y",
        install_command: str = "python -m pip install --quiet mini-swe-agent",
    ):
        self.package = package
        self.command_template = command_template
        self.install_command = install_command

    def capabilities(self) -> AdapterCapabilities:
        return AdapterCapabilities(
            name=self.name,
            version=self.package,
            resume_mode="none",
            model_contract="openai-compatible",
            needs_network=True,
        )

    def install(self, sandbox: Sandbox) -> None:
        result = sandbox.exec(self.install_command, timeout=900)
        if not result.ok:
            raise RuntimeError(f"mini-swe-agent install failed: {result.combined_output()[:1000]}")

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
        command = self.command_template.format(
            instruction=shlex.quote(task.instruction),
            model=shlex.quote(model),
        )
        env = (
            f"OPENAI_API_BASE={shlex.quote(model_base_url)} "
            f"OPENAI_API_KEY={shlex.quote(api_key or 'evalops-gateway')} "
            f"MSWEA_COST_TRACKING=ignore_errors"
        )
        started = time.time()
        result = sandbox.exec(f"{env} {command}", timeout=timeout)
        return AgentResult(
            exit_code=result.exit_code,
            duration_s=time.time() - started,
            stdout=result.stdout[-20000:],
            stderr=result.stderr[-20000:],
            timed_out=result.timed_out,
        )
