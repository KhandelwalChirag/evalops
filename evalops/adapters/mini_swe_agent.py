"""mini-swe-agent adapter.

The simplest real harness (the SWE-bench authors' minimal agent): a bash-only
loop that works with any tool-calling model. It is the recommended first real
adapter because it exercises the full pipeline with minimal integration
surface.

v2 (2.4.x) changed two things that matter here and are not optional:

- A first run with no global config launches an interactive setup wizard. There
  is no TTY inside a sandbox, so it aborts and the trial dies. `MSWEA_CONFIGURED`
  suppresses the wizard; the model endpoint comes from the environment instead.
- The model call retries with exponential backoff (up to 10 attempts, 60 s
  apart). Unbounded retries inside the harness would both hide failures and
  explode wall-clock, so the adapter bounds them. evalops, not the harness, owns
  retry policy.
- After the agent says it is done, the default agent class waits at an
  interactive prompt for another task. With no TTY it aborts a completed run,
  so `--exit-immediately` turns "finished" into "exit".

The adapter contract (install → run → platform collects the working tree) is the
stable part; the command template is a field so it can be corrected without
touching anything else.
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
        package: str = "mini-swe-agent>=2.4,<3",
        command_template: str = (
            "mini -c mini.yaml -c agent.step_limit={max_steps} "
            "-t {instruction} -m {model} -y --exit-immediately"
        ),
        install_command: str | None = None,
        max_steps: int = 60,
    ):
        self.package = package
        self.command_template = command_template
        # v2 ships `agent.step_limit: 0` (unbounded). An unbounded harness is
        # both a cost hazard and a quota hazard on free tiers, so evalops bounds
        # it per trial and discloses the bound in the run config.
        self.max_steps = int(max_steps)
        # `mcp` is an optional import that the litellm model path touches; without
        # it every call raises ModuleNotFoundError inside litellm and the agent
        # retries until its budget is gone.
        # Portable install: benchmark images vary. Ubuntu ships `python3` (no
        # `python`) and marks its environment externally managed (PEP 668), so
        # a naive `python -m pip install` fails before the harness ever runs.
        self.install_command = install_command or (
            "if command -v python >/dev/null 2>&1; then PY=python; else PY=python3; fi; "
            f"$PY -m pip install --quiet --break-system-packages {shlex.quote(package)} mcp"
        )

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

    def environment(
        self,
        *,
        model_base_url: str,
        api_key: str,
        model_retries: int = 2,
    ) -> dict[str, str]:
        """Environment for the harness process inside the sandbox.

        `api_key` is a placeholder whenever evalops' gateway is in front; the
        orchestrator never hands the real credential to a sandbox.
        """
        return {
            "OPENAI_API_BASE": model_base_url,
            "OPENAI_API_KEY": api_key or "evalops-gateway",
            # v2 setup wizard: without this it prompts and aborts (no TTY).
            "MSWEA_CONFIGURED": "true",
            "MSWEA_COST_TRACKING": "ignore_errors",
            # Bounded harness retries; evalops classifies and bounds retries.
            "MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT": str(model_retries),
        }

    def harness_model(self, model: str) -> str:
        """The model id as the harness must send it.

        litellm reads the first path segment as a *provider* name, so a plain
        model id like `nvidia/nemotron-3-ultra-550b-a55b` is rejected with
        "LLM Provider NOT provided" — even though the endpoint speaks the
        OpenAI protocol. Routing it through litellm's `openai` provider is also
        what keeps every call on the evalops gateway, where it is transcribed
        and costed.

        `litellm:` is the escape hatch for harnesses that must use a
        provider-native route.
        """
        if not model:
            return model
        if model.startswith("litellm:"):
            return model.split(":", 1)[1]
        if model.startswith("openai/"):
            return model
        return f"openai/{model}"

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
            model=shlex.quote(self.harness_model(model)),
            max_steps=self.max_steps,
        )
        env = " ".join(
            f"{name}={shlex.quote(value)}"
            for name, value in self.environment(model_base_url=model_base_url, api_key=api_key).items()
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
