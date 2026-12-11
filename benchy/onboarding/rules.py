"""Benchmark- and harness-family rules used by the setup agent prompt.

These are *constraints and hints*, never hardcoded manifests. The deterministic
scanner remains the source of a safe baseline manifest and the gate runner is
the only authority on whether a manifest may freeze.

The rules exist so an assistant (Claude Code, Codex, OpenCode, or a builtin
OpenAI-compatible model) knows what to inspect and which failure modes matter
for the selected benchmark and harness family. They are serialisable so the
exact rules shown to the assistant can be recorded as evidence.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

BENCHMARK_FAMILY_ALIASES = {
    "terminal-bench": "terminal-bench",
    "terminal_bench": "terminal-bench",
    "terminalbench": "terminal-bench",
    "tb": "terminal-bench",
    "tbench": "terminal-bench",
    "terminal-bench-2": "terminal-bench",
    "swe-bench": "swe-bench",
    "swe_bench": "swe-bench",
    "swebench": "swe-bench",
    "swe": "swe-bench",
    "patch": "swe-bench",
    "generic": "generic",
    "": "generic",
}

HARNESS_FAMILY_ALIASES = {
    "mini-swe-agent": "mini-swe-agent",
    "mini_swe_agent": "mini-swe-agent",
    "minisweagent": "mini-swe-agent",
    "mini": "mini-swe-agent",
    "aider": "aider",
    "aider-chat": "aider",
    "opencode": "opencode",
    "open-code": "opencode",
    "claude-code": "claude-code",
    "claudecode": "claude-code",
    "codex": "codex",
    "codex-cli": "codex",
    "demo-harness": "demo-harness",
    "demo": "demo-harness",
    "cline": "cline",
    "generic": "generic",
    "": "generic",
}


@dataclass(frozen=True)
class BenchmarkRules:
    """Rules for the benchmark that will consume the harness."""

    family: str
    verifier_mode: str
    artifact_mode: str
    required_manifest_fields: tuple[str, ...]
    artifact_requirements: tuple[str, ...]
    headless_requirements: tuple[str, ...]
    likely_commands: tuple[str, ...]
    inspect: tuple[str, ...]
    constraints: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "verifier_mode": self.verifier_mode,
            "artifact_mode": self.artifact_mode,
            "required_manifest_fields": list(self.required_manifest_fields),
            "artifact_requirements": list(self.artifact_requirements),
            "headless_requirements": list(self.headless_requirements),
            "likely_commands": list(self.likely_commands),
            "inspect": list(self.inspect),
            "constraints": list(self.constraints),
        }

    def prompt(self) -> str:
        lines = [
            f"Benchmark family: {self.family}",
            f"Verifier mode: {self.verifier_mode}",
            f"Preferred artifact mode: {self.artifact_mode}",
            "",
            "Required manifest fields:",
            *[f"- {item}" for item in self.required_manifest_fields],
            "",
            "Artifact requirements:",
            *[f"- {item}" for item in self.artifact_requirements],
            "",
            "Headless requirements:",
            *[f"- {item}" for item in self.headless_requirements],
            "",
            "Likely commands / conventions:",
            *[f"- {item}" for item in self.likely_commands],
            "",
            "You must inspect:",
            *[f"- {item}" for item in self.inspect],
        ]
        if self.constraints:
            lines.extend(["", "Hard constraints:", *[f"- {item}" for item in self.constraints]])
        return "\n".join(lines)


@dataclass(frozen=True)
class HarnessRules:
    """Rules and hypotheses for the selected agent harness family."""

    family: str
    language: str
    install_kind: str
    likely_install: str
    likely_entrypoint: str
    required_env: tuple[str, ...]
    headless_flags: tuple[str, ...]
    artifact_mode: str
    inspect: tuple[str, ...]
    risks: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "family": self.family,
            "language": self.language,
            "install_kind": self.install_kind,
            "likely_install": self.likely_install,
            "likely_entrypoint": self.likely_entrypoint,
            "required_env": list(self.required_env),
            "headless_flags": list(self.headless_flags),
            "artifact_mode": self.artifact_mode,
            "inspect": list(self.inspect),
            "risks": list(self.risks),
        }

    def prompt(self) -> str:
        lines = [
            f"Harness family: {self.family}",
            f"Primary language: {self.language}",
            f"Expected install kind: {self.install_kind}",
            f"Likely install: {self.likely_install or 'discover from checked-in metadata'}",
            f"Likely headless entrypoint: {self.likely_entrypoint or 'discover from README/CLI help'}",
            f"Artifact mode: {self.artifact_mode}",
            "",
            "Likely environment contract:",
            *([f"- {item}" for item in self.required_env] or ["- no fixed environment variables"]),
            "",
            "Headless / non-interactive flags to verify:",
            *([f"- {item}" for item in self.headless_flags] or ["- none known; verify with --help"]),
            "",
            "You must inspect:",
            *[f"- {item}" for item in self.inspect],
        ]
        if self.risks:
            lines.extend(["", "Risks to resolve before proposing:", *[f"- {item}" for item in self.risks]])
        return "\n".join(lines)


_TERMINAL_BENCH = BenchmarkRules(
    family="terminal-bench",
    verifier_mode="artifact",
    artifact_mode="diff",
    required_manifest_fields=(
        "name",
        "version",
        "source.repo_url",
        "source.commit (trusted; never invent it)",
        "install.kind/command/workdir/timeout_s",
        "entrypoint.command_template with {instruction}",
        "entrypoint.workdir",
        "entrypoint.env",
        "model_contract (OpenAI-compatible base URL/key/model env names)",
        "headless.stdin=closed, headless.tty=false",
        "artifacts.collect",
        "capabilities.timeout_s/max_steps/network",
        "resources.cpus/memory_mb/disk_mb",
        "health.version_command",
    ),
    artifact_requirements=(
        "The harness works inside /workspace and creates task artifacts there.",
        "Collect the workspace as a diff (mode=diff) so pre-existing task files are not hidden.",
        "Never edit task files, tests, verifiers, or gold material; the task workspace is read/write only for the agent's solution.",
        "Declare artifact paths inside /workspace; never collect /etc, /proc, /sys, home directories, or secret files.",
    ),
    headless_requirements=(
        "stdin must be closed or empty and no TTY may be requested.",
        "Pass every non-interactive flag the CLI documents; do not rely on a default prompt.",
        "The process must exit after one task; no daemon, watcher, or background server.",
        "The model endpoint must come from {base_url}/{api_key} placeholders or declared env vars, never a literal key.",
    ),
    likely_commands=(
        "Pass the task instruction as one shell-quoted argument, not as stdin text unless the harness documents stdin mode.",
        "Use an exact, checked-in version or source commit; never install mutable latest/main/master.",
        "Use `artifacts.collect=[{path: '.', required: false, mode: 'diff'}]` when the harness edits the workspace.",
        "Version smoke: `<entrypoint> --version` or `--help`; smoke task: create response.txt containing ok.",
    ),
    inspect=(
        "README, AGENTS.md, CONTRIBUTING, and docs for the headless command and model flags.",
        "pyproject.toml/package.json/setup.cfg for the installed console entrypoint and exact version.",
        "CLI --help output for non-interactive flags, output formats, and exit behaviour.",
        "Dockerfile and CI workflows for the runtime image, package manager, and required tools.",
        "Any examples that pass a model base URL, API key, or step limit.",
    ),
    constraints=(
        "The benchmark verifier owns the task; the harness may only change the solution workspace.",
        "Do not propose commands that read secrets, the Docker socket, /proc, /sys, or control-plane files.",
        "Do not add test/verifier content to the repository or the manifest.",
    ),
)

_SWE_BENCH = BenchmarkRules(
    family="swe-bench",
    verifier_mode="patch",
    artifact_mode="diff",
    required_manifest_fields=(
        "name",
        "version",
        "source.repo_url",
        "source.commit (trusted; never invent it)",
        "install.kind/command/workdir/timeout_s",
        "entrypoint.command_template with {instruction}",
        "entrypoint.workdir=/workspace",
        "model_contract",
        "headless.stdin=closed, headless.tty=false",
        "artifacts.collect (workspace diff preferred)",
        "capabilities.timeout_s/max_steps/network",
        "resources.cpus/memory_mb/disk_mb",
        "health.version_command",
    ),
    artifact_requirements=(
        "The harness edits the checked-out repository in /workspace in place; the verifier computes the patch.",
        "Prefer collecting the workspace as a diff; do not require the harness to commit or push.",
        "Never modify tests, verifier scripts, or gold patch files. The solution belongs in source files.",
        "If the harness writes a patch file, declare that file inside /workspace but keep the workspace diff as the primary artifact.",
    ),
    headless_requirements=(
        "stdin closed, no TTY, and an explicit non-interactive/yes flag.",
        "No commit, no editor, no auto-update, no background process that outlives the task.",
        "Model base URL/key/model must be placeholders or declared env vars.",
    ),
    likely_commands=(
        "Use `git diff` semantics; the harness should leave the working tree modified, not committed.",
        "Avoid flags that rewrite tests or auto-commit (for example `--no-auto-commits` for Aider).",
        "Pin the install to the checked-in source commit or an exact package version.",
        "Version smoke: `--version`/`--help`; smoke task: make a small repository edit and exit 0.",
    ),
    inspect=(
        "README/AGENTS.md for the agent workflow and patch expectations.",
        "Package metadata and console entrypoints.",
        "CLI help for edit format, auto-commit, approval, and non-interactive flags.",
        "Test commands to understand what the verifier will run, without editing tests.",
    ),
    constraints=(
        "The verifier owns tests and gold patches; never write them.",
        "The harness must not commit, amend, rebase, or push the task repository.",
        "Do not propose secret reads, Docker socket access, or control-plane access.",
    ),
)

_GENERIC_BENCHMARK = BenchmarkRules(
    family="generic",
    verifier_mode="unknown",
    artifact_mode="diff",
    required_manifest_fields=(
        "name",
        "version",
        "source.repo_url",
        "source.commit (trusted; never invent it)",
        "install.kind/command/workdir/timeout_s",
        "entrypoint.command_template with {instruction}",
        "entrypoint.workdir",
        "model_contract",
        "headless.stdin=closed, headless.tty=false",
        "artifacts.collect",
        "capabilities.timeout_s/network",
        "resources.cpus/memory_mb/disk_mb",
        "health.version_command",
    ),
    artifact_requirements=(
        "Discover from the benchmark/README what the verifier reads.",
        "Default to collecting the workspace as a diff; never hide pre-existing files.",
        "Declare only paths the verifier needs; keep artifact paths inside the workspace.",
    ),
    headless_requirements=(
        "stdin closed or empty, no TTY, explicit non-interactive flags, and exit after one task.",
        "The model endpoint must be configurable through env placeholders.",
    ),
    likely_commands=(
        "Look for a documented CLI/SDK entrypoint before guessing a package script.",
        "Pin installs to an exact version or checked-in commit.",
        "If no headless entrypoint is documented, return unsupported with a precise reason instead of inventing one.",
    ),
    inspect=(
        "README, AGENTS.md, CONTRIBUTING, and docs for the verifier contract.",
        "Package metadata, scripts, and console entrypoints.",
        "CLI help output and examples for headless/model flags.",
        "Dockerfiles and CI workflows for the runtime image.",
    ),
    constraints=(
        "Never invent a verifier or edit benchmark content.",
        "Do not propose secret reads, Docker socket access, control-plane access, or GUI automation.",
    ),
)

_BENCHMARK_RULES = {
    "terminal-bench": _TERMINAL_BENCH,
    "swe-bench": _SWE_BENCH,
    "generic": _GENERIC_BENCHMARK,
}

_DEMO_HARNESS = HarnessRules(
    family="demo-harness",
    language="Python",
    install_kind="none",
    likely_install="",
    likely_entrypoint=(
        "python harness.py --instruction {instruction} --model {model} "
        "--workdir {workdir} --max-steps {max_steps}"
    ),
    required_env=("OPENAI_API_BASE", "OPENAI_API_KEY", "BENCHY_MODEL"),
    headless_flags=("--version", "--help-agent"),
    artifact_mode="diff",
    inspect=("harness.py argument parser", "README for the fixture protocol"),
    risks=("The deterministic fixture is only a test harness, not a production agent.",),
)

_MINI_SWE_AGENT = HarnessRules(
    family="mini-swe-agent",
    language="Python",
    install_kind="pip",
    likely_install=(
        "SETUPTOOLS_SCM_PRETEND_VERSION=<exact version> python -m pip install "
        "--quiet --no-cache-dir --break-system-packages ."
    ),
    likely_entrypoint=(
        "mini -c mini.yaml -c agent.step_limit={max_steps} -t {instruction} "
        "-m openai/{model} -y --exit-immediately"
    ),
    required_env=(
        "OPENAI_API_BASE={base_url}",
        "OPENAI_API_KEY={api_key}",
        "MSWEA_CONFIGURED=true",
        "MSWEA_COST_TRACKING=ignore_errors",
    ),
    headless_flags=("-y", "--exit-immediately"),
    artifact_mode="diff",
    inspect=(
        "pyproject.toml for the `mini` console script and version attribute.",
        "README/examples for `-t`, `-m`, `-c`, step-limit, and exit flags.",
        "Any bundled mini.yaml or agent config the CLI expects.",
    ),
    risks=(
        "setuptools-scm may need a version pretence because the probe copy does not include .git.",
        "The CLI can hang waiting for confirmation without -y/--exit-immediately.",
    ),
)

_AIDER = HarnessRules(
    family="aider",
    language="Python",
    install_kind="pip",
    likely_install=(
        "SETUPTOOLS_SCM_PRETEND_VERSION=<exact version> python -m pip install "
        "--quiet --no-cache-dir --break-system-packages ."
    ),
    likely_entrypoint=(
        "aider --message {instruction} --yes --no-auto-commits --no-check-update "
        "--no-stream --edit-format whole --model openai/{model} "
        "--openai-api-base {base_url} --openai-api-key {api_key}"
    ),
    required_env=(
        "OPENAI_API_BASE={base_url}",
        "OPENAI_API_KEY={api_key}",
        "AIDER_MODEL=openai/{model}",
    ),
    headless_flags=(
        "--yes",
        "--no-auto-commits",
        "--no-check-update",
        "--no-stream",
        "--edit-format",
        "whole",
    ),
    artifact_mode="diff",
    inspect=(
        "pyproject.toml for the `aider` script and setuptools-scm version.",
        "README and `aider --help` for non-interactive, model, and base-URL flags.",
        "Any .aider.conf.yml or docs that change config discovery.",
    ),
    risks=(
        "Aider may auto-commit or open an editor if the non-interactive flags are missing.",
        "Aider's setuptools-scm build needs the checked-in package data; pin the version explicitly.",
    ),
)

_OPENCODE = HarnessRules(
    family="opencode",
    language="TypeScript/Bun",
    install_kind="npm",
    likely_install="npm install -g --no-fund --no-audit opencode-ai@<exact version>",
    likely_entrypoint="opencode run --model benchy/{model} --auto {instruction}",
    required_env=(
        "OPENAI_API_BASE={base_url}",
        "OPENAI_API_KEY={api_key}",
        "OPENCODE_CONFIG_CONTENT=<json provider config with baseURL/apiKey/{model}>",
        "OPENCODE_DISABLE_AUTOUPDATE=true",
        "OPENCODE_DISABLE_DEFAULT_PLUGINS=true",
        "OPENCODE_DISABLE_LSP_DOWNLOAD=true",
    ),
    headless_flags=("run", "--auto"),
    artifact_mode="diff",
    inspect=(
        "Nested packages/*/package.json for the publishable version and bin entry.",
        "README/docs for `opencode run`, provider config discovery, and non-interactive flags.",
        "Any OPENCODE_CONFIG / OPENCODE_CONFIG_CONTENT contract and auto-update behaviour.",
    ),
    risks=(
        "The publishable version may live in a workspace package, not the root package.json.",
        "Config discovery and exit behaviour must be proven by gates; do not assume `--auto` is enough.",
        "OpenCode may attempt auto-update or LSP downloads; disable them explicitly.",
    ),
)

_CLAUDE_CODE = HarnessRules(
    family="claude-code",
    language="TypeScript/Node",
    install_kind="npm",
    likely_install="npm install -g --no-fund --no-audit @anthropic-ai/claude-code@<exact version>",
    likely_entrypoint="claude -p --output-format stream-json {instruction}",
    required_env=(
        "ANTHROPIC_BASE_URL={base_url}",
        "ANTHROPIC_API_KEY={api_key}",
    ),
    headless_flags=("-p", "--output-format", "--permission-mode"),
    artifact_mode="diff",
    inspect=(
        "package.json version and `claude --help` for print mode/output format.",
        "Docs for permission modes, allowed tools, and non-interactive exit.",
    ),
    risks=(
        "Print mode may still request permissions unless a restricted permission mode is configured.",
        "Do not pass a real API key in the manifest; use placeholders.",
    ),
)

_CODEX = HarnessRules(
    family="codex",
    language="Rust/Node",
    install_kind="npm",
    likely_install="npm install -g --no-fund --no-audit @openai/codex@<exact version>",
    likely_entrypoint="codex exec --sandbox workspace-write --skip-git-repo-check {instruction}",
    required_env=(
        "OPENAI_API_BASE={base_url}",
        "OPENAI_API_KEY={api_key}",
    ),
    headless_flags=("exec", "--sandbox", "--skip-git-repo-check"),
    artifact_mode="diff",
    inspect=(
        "package.json version and `codex exec --help` for sandbox/approval flags.",
        "Docs for model provider/base URL and non-interactive exec mode.",
    ),
    risks=(
        "The sandbox mode must allow workspace edits but not host access.",
        "Verify that exec does not wait for approval or a TTY.",
    ),
)

_GENERIC_HARNESS = HarnessRules(
    family="generic",
    language="unknown",
    install_kind="unknown",
    likely_install="",
    likely_entrypoint="",
    required_env=(),
    headless_flags=(),
    artifact_mode="diff",
    inspect=(
        "README/AGENTS.md for the documented CLI or SDK entrypoint.",
        "pyproject.toml/package.json for scripts, bins, and exact versions.",
        "CLI --help output for non-interactive flags and model configuration.",
        "CI workflows and Dockerfiles for the runtime and package manager.",
    ),
    risks=(
        "Do not guess a mutating command from a README slogan; require a documented entrypoint.",
        "If there is no headless entrypoint, return unsupported with evidence.",
    ),
)

_CLINE = HarnessRules(
    family="cline",
    language="TypeScript",
    install_kind="none",
    likely_install="",
    likely_entrypoint="",
    required_env=(),
    headless_flags=(),
    artifact_mode="diff",
    inspect=(
        "Search for a documented headless CLI or SDK; a VS Code extension is not enough.",
        "README, docs, and package metadata for a non-GUI entrypoint.",
    ),
    risks=(
        "Cline is GUI-first. Do not automate VS Code. Return unsupported unless a real headless CLI/SDK is documented.",
    ),
)

_HARNESS_RULES = {
    "mini-swe-agent": _MINI_SWE_AGENT,
    "aider": _AIDER,
    "opencode": _OPENCODE,
    "claude-code": _CLAUDE_CODE,
    "codex": _CODEX,
    "demo-harness": _DEMO_HARNESS,
    "cline": _CLINE,
    "generic": _GENERIC_HARNESS,
}
BENCHMARK_RULES = _BENCHMARK_RULES
HARNESS_RULES = _HARNESS_RULES


def benchmark_rules(family: str | None) -> BenchmarkRules:
    key = (family or "").strip().lower()
    return _BENCHMARK_RULES.get(BENCHMARK_FAMILY_ALIASES.get(key, "generic"), _GENERIC_BENCHMARK)


def harness_rules(family: str | None) -> HarnessRules:
    key = (family or "").strip().lower()
    return _HARNESS_RULES.get(HARNESS_FAMILY_ALIASES.get(key, "generic"), _GENERIC_HARNESS)


# The JSON shape the assistant must return. ``manifest`` is the complete
# HarnessManifest draft; ``commands`` is an optional bounded exploration round.
SETUP_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "manifest": {"type": "object"},
        "unsupported": {"type": "boolean"},
        "reason": {"type": "string"},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "unresolved": {"type": "array", "items": {"type": "string"}},
        "rationale": {"type": "string"},
        "commands": {
            "type": "array",
            "maxItems": 5,
            "items": {"type": "string"},
            "description": "Optional safe read-only probes; denied by the agent tool policy.",
        },
        "overlay": {
            "type": "array",
            "maxItems": 8,
            "description": (
                "Optional overlay files that repair a setup defect. Accepted only on a repair "
                "round (after a gate failure). Written through the fs.write guard; the runtime "
                "computes metadata.overlay.digest - never send a digest."
            ),
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "content"],
                "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            },
        },
    },
    "anyOf": [
        {"required": ["manifest"]},
        {"required": ["unsupported"]},
        {"required": ["commands"]},
    ],
}


def rules_context(
    *, benchmark_family: str | None, harness_family: str | None
) -> dict[str, Any]:
    bench = benchmark_rules(benchmark_family)
    harness = harness_rules(harness_family)
    return {
        "benchmark": bench.to_dict(),
        "harness": harness.to_dict(),
        "benchmark_prompt": bench.prompt(),
        "harness_prompt": harness.prompt(),
        "response_schema": SETUP_RESPONSE_SCHEMA,
    }


__all__ = [
    "BENCHMARK_FAMILY_ALIASES",
    "BENCHMARK_RULES",
    "HARNESS_FAMILY_ALIASES",
    "HARNESS_RULES",
    "BenchmarkRules",
    "HarnessRules",
    "SETUP_RESPONSE_SCHEMA",
    "benchmark_rules",
    "harness_rules",
    "rules_context",
]
