"""mini-swe-agent adapter: the sandbox-side invocation contract.

These are cheap assertions about a command string, but each one encodes a
failure that costs a full trial when wrong (non-interactive wizard, missing mcp
import, unbounded harness retries).
"""

from __future__ import annotations

from evalops.adapters.mini_swe_agent import MiniSweAgentAdapter
from evalops.core.models import Task
from evalops.exec.base import ExecResult


class _RecordingSandbox:
    def __init__(self, exit_code: int = 0):
        self.commands: list[str] = []
        self.exit_code = exit_code

    def exec(self, command: str, timeout: int = 0) -> ExecResult:
        self.commands.append(command)
        return ExecResult(exit_code=self.exit_code)


def _task() -> Task:
    return Task(task_id="t", instruction="make a file", base_image="python:3.11-slim")


def test_environment_suppresses_v2_setup_wizard():
    env = MiniSweAgentAdapter().environment(model_base_url="http://gw:8080", api_key="placeholder")
    # Without this, v2 prompts for a global config and aborts with no TTY.
    assert env["MSWEA_CONFIGURED"] == "true"
    assert env["OPENAI_API_BASE"] == "http://gw:8080"
    assert env["OPENAI_API_KEY"] == "placeholder"


def test_environment_bounds_harness_retries():
    env = MiniSweAgentAdapter().environment(model_base_url="http://gw:8080", api_key="p")
    # evalops owns retry policy; the harness may not sit in a 10-attempt backoff.
    assert env["MSWEA_MODEL_RETRY_STOP_AFTER_ATTEMPT"] == "2"


def test_install_includes_mcp_for_the_litellm_path():
    assert "mcp" in MiniSweAgentAdapter().install_command


def test_install_is_portable_across_benchmark_images():
    """Ubuntu images ship `python3` and are PEP 668 externally managed."""
    command = MiniSweAgentAdapter().install_command
    assert "python3" in command
    assert "--break-system-packages" in command


def test_model_ids_are_routed_through_the_openai_provider():
    """litellm reads the first segment as a provider name.

    `nvidia/nemotron-3-ultra-550b-a55b` on an OpenAI-compatible endpoint must be
    sent as `openai/nvidia/nemotron-3-ultra-550b-a55b`, or litellm refuses it
    with "LLM Provider NOT provided".
    """
    adapter = MiniSweAgentAdapter()
    assert adapter.harness_model("nvidia/nemotron-3-ultra-550b-a55b") == (
        "openai/nvidia/nemotron-3-ultra-550b-a55b"
    )
    assert adapter.harness_model("cohere/north-mini-code:free") == (
        "openai/cohere/north-mini-code:free"
    )
    # already routed, and the escape hatch
    assert adapter.harness_model("openai/gpt-4o") == "openai/gpt-4o"
    assert adapter.harness_model("litellm:ollama/llama3") == "ollama/llama3"


def test_run_command_carries_env_model_and_quoted_instruction():
    sandbox = _RecordingSandbox()
    task = Task(task_id="t", instruction="write 'hello world' to a file")
    MiniSweAgentAdapter().run(
        sandbox, task, model="openai/vendor/model:free", model_base_url="http://gw:8080", api_key="placeholder"
    )

    command = sandbox.commands[0]
    assert command.startswith("OPENAI_API_BASE=http://gw:8080 ")
    assert "MSWEA_CONFIGURED=true" in command
    assert "-c mini.yaml -c agent.step_limit=60" in command
    assert "-t" in command
    assert "-m openai/vendor/model:free" in command
    assert "-y" in command
    # v2's default agent prompts for another task when the agent finishes.
    assert "--exit-immediately" in command
    # Instruction is shell-quoted, not interpolated raw.
    assert "'write '\"'\"'hello world'\"'\"' to a file'" in command


def test_step_limit_is_configurable_and_recorded():
    sandbox = _RecordingSandbox()
    adapter = MiniSweAgentAdapter(max_steps=12)
    adapter.run(
        sandbox, _task(), model="openai/vendor/model", model_base_url="http://gw:8080", api_key="p"
    )
    assert "agent.step_limit=12" in sandbox.commands[0]


def test_harness_config_is_reported_for_mini():
    from evalops.cli import _harness_config

    assert _harness_config(MiniSweAgentAdapter(max_steps=7)) == {"max_steps": 7}
    assert _harness_config(object()) == {}


def test_install_failure_is_loud():
    import pytest

    sandbox = _RecordingSandbox(exit_code=1)
    with pytest.raises(RuntimeError, match="install failed"):
        MiniSweAgentAdapter().install(sandbox)
