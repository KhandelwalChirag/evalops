"""Bounded onboarding agent with typed tools, an assistant, and a proposal gate.

The agent can inspect and run safe read-only commands in a disposable probe
copy of the repository. It cannot write the repo, read secrets/gold, reach the
control plane, or call a tool that does not exist. Every step is traced and
budgeted.

An optional :class:`~benchy.onboarding.assistant.SetupAssistant` (Claude Code,
Codex, OpenCode, or an OpenAI-compatible builtin model) proposes the manifest
after reading benchmark/harness rules and the deterministic inventory. Gate
failures are fed back for at most two repair iterations. The deterministic
scanner is the safety net: when no assistant is configured, or the assistant is
unavailable/invalid/over budget, it produces the same baseline proposal it
always did. Only gates decide whether a manifest can freeze.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Optional

from benchy.domain import AgentStep, Proposal
from benchy.harness_budget import budget_from_manifest, derive_budget
from benchy.hashing import canonical_json, file_digest, hash_tree, now, sha256_json, sha256_text
from benchy.ids import new_id
from benchy.onboarding.classify import (
    ATTEMPT_TIMEOUT_S,
    MAX_ATTEMPTS,
    MAX_OVERLAY_WRITES,
    RAISE_APPLIED_BUDGET,
    SETUP_FIXABLE,
    SETUP_PHASE_TIMEOUT_S,
    RepairDecision,
    decide,
)
from benchy.onboarding.assistant import (
    AssistantBudgetExceeded,
    AssistantRequest,
    AssistantResponse,
    SetupAssistant,
    redact_secrets,
    redact_url,
)
from benchy.onboarding.overlay import (
    OverlayPolicyError,
    overlay_digest,
    overlay_files,
    overlay_metadata,
    resolve_overlay_path,
    store_overlay,
    write_overlay_file,
)
from benchy.onboarding.rules import benchmark_rules, harness_rules, rules_context
from benchy.onboarding.scanner import Inventory, probe_base_image, propose_manifest
from benchy.states import AgentRunStatus


ALLOWED_TOOLS = frozenset(
    {
        "fs.list",
        "fs.read",
        "fs.stat",
        "fs.write",
        "shell.run",
        "git.clone",
        "git.diff",
        "http.get",
        "manifest.propose",
        "report.finish",
    }
)

DENIED_TOOLS = frozenset(
    {
        "task.edit",
        "test.edit",
        "verifier.edit",
        "gold.read",
        "score.write",
        "secret.read",
        "docker.sock",
        "controlplane.exec",
    }
)

SAFE_COMMAND_PREFIXES = (
    "ls",
    "cat",
    "head",
    "tail",
    "grep",
    "rg",
    "which",
    "command -v",
    "python --version",
    "python3 --version",
    "pip --version",
    "pip3 --version",
    "python -m pip --version",
    "python -m pip show",
    "npm --version",
    "node --version",
    "bun --version",
    "uv --version",
    "pnpm --version",
    "yarn --version",
    "go version",
    "cargo --version",
    "rustc --version",
    "make --version",
    "git status",
    "git log",
    "git diff",
    "git rev-parse",
    "git show",
    "git remote -v",
    "sed -n",
    "wc",
)

DENIED_PATTERNS = (
    "rm ",
    "rm -",
    "sudo",
    "chmod",
    "chown",
    "mkfs",
    "mount",
    "ssh ",
    "scp ",
    "curl ",
    "wget ",
    "docker",
    "podman",
    "kubectl",
    "systemctl",
    "/etc/",
    "/proc/",
    "/sys/",
    ".ssh",
    "authorized_keys",
    "169.254.169.254",
    "metadata.google.internal",
    ".env",
    ".pem",
    ".key",
    "id_rsa",
    "os.system",
    "subprocess",
    "eval(",
    "exec(",
)

HTTP_ALLOWLIST = (
    "github.com",
    "raw.githubusercontent.com",
    "pypi.org",
    "npmjs.com",
    "docs.python.org",
)

# An assistant may ask the agent to run read-only probes before it proposes a
# manifest. One round is enough; more would be an unbounded exploration loop.
MAX_COMMAND_ROUNDS = 1
MAX_COMMANDS_PER_ROUND = 5
MAX_REPAIR_ITERATIONS = 2
# E2c: one log entry quotes a failure detail; the classifier already redacts
# and bounds what it stores, so the audit trail quotes a shorter excerpt.
_REPAIR_DETAIL_LIMIT = 600

# §3.1 bounds on one assistant-authored overlay response. The hard per-file and
# per-tree limits stay in ``overlay.py``; these bound what one completion may
# carry so the bytes fit the 8000-token completion budget.
MAX_OVERLAY_FILES_PER_RESPONSE = 8
MAX_OVERLAY_BYTES_PER_RESPONSE = 12 * 1024

# High-signal manifest fields compared between the assistant proposal and the
# deterministic baseline. Identity/status/source are intentionally excluded
# because the agent assigns or overwrites them.
_COMPARISON_FIELDS = (
    "name",
    "version",
    "install.kind",
    "install.command",
    "install.workdir",
    "install.timeout_s",
    "entrypoint.command_template",
    "entrypoint.workdir",
    "headless.stdin",
    "headless.tty",
    "capabilities.timeout_s",
    "capabilities.max_steps",
    "capabilities.network",
    "model_contract.api",
    "model_contract.base_url_env",
    "model_contract.api_key_env",
    "model_contract.model_env",
    "resources.cpus",
    "resources.memory_mb",
    "resources.disk_mb",
    "health.version_command",
    "artifacts.collect",
)


_FORBIDDEN_MANIFEST_COMMANDS = (
    (re.compile(r"/var/run/docker\.sock|docker\.sock", re.IGNORECASE), "Docker socket access"),
    (re.compile(r"/proc/|/sys/|/dev/", re.IGNORECASE), "host pseudo-filesystem access"),
    (re.compile(r"/etc/(?:shadow|passwd)|\.ssh|id_rsa|\.aws|\.pem\b|\.key\b", re.IGNORECASE), "secret/credential access"),
    (re.compile(r"metadata\.google\.internal|169\.254\.169\.254", re.IGNORECASE), "cloud metadata access"),
    (re.compile(r"\b(?:sudo|nsenter|chroot|mkfs)\b", re.IGNORECASE), "privilege escalation"),
    (re.compile(r"--privileged\b|\bmount\s+", re.IGNORECASE), "host namespace access"),
    (re.compile(r"\|\s*(?:sh|bash|zsh)\b|bash\s+<\(|\bcurl\b[^\n]*\|\s*\w", re.IGNORECASE), "pipe-to-shell install"),
    (re.compile(r"\$\(|`", re.IGNORECASE), "command substitution"),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*\s+/(?:\s|$)", re.IGNORECASE), "destructive root removal"),
)
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+!-]*$")
_IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]*$")
_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)


class ToolPolicyError(RuntimeError):
    """A refused tool call. ``code`` is the stable machine-readable reason."""

    def __init__(self, message: str = "", *, code: str = "", path: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.path = path


class BudgetExhausted(RuntimeError):
    pass


class _GateRunnerFailure(RuntimeError):
    """A gate runner exception that must keep its original service semantics."""


@dataclass
class AgentBudgets:
    max_steps: int = 40
    max_tool_calls: int = 80
    max_tokens: int = 150_000
    max_cost_usd: float = 2.0
    max_wall_clock_s: int = 600


@dataclass
class AgentSpec:
    name: str = "harness-onboarding"
    version: str = "1.0.0"
    purpose: str = "Inspect a repository and propose a gated harness manifest."
    tools: tuple[str, ...] = tuple(sorted(ALLOWED_TOOLS))
    budgets: AgentBudgets = field(default_factory=AgentBudgets)
    network: str = "allowlist"
    repo_write: bool = False
    write_paths: tuple[str, ...] = ("/proposal/**",)
    # E2a: the only writable tree. None means "no write channel" (§1.2 guard).
    overlay_root: Optional[Path] = None
    output_schema: str = "HarnessManifestDraft"
    stop_conditions: tuple[str, ...] = (
        "schema_valid",
        "gate_passed",
        "budget_exhausted",
        "repeated_tool_call",
        "unsafe_action",
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "name": self.name,
            "version": self.version,
            "purpose": self.purpose,
            "tools": list(self.tools),
            "budgets": {
                "max_steps": self.budgets.max_steps,
                "max_tool_calls": self.budgets.max_tool_calls,
                "max_tokens": self.budgets.max_tokens,
                "max_cost_usd": self.budgets.max_cost_usd,
                "max_wall_clock_s": self.budgets.max_wall_clock_s,
            },
            "permissions": {
                "network": self.network,
                "secrets": "none",
                "repo_write": self.repo_write,
                "write_paths": list(self.write_paths),
                "overlay_root": str(self.overlay_root) if self.overlay_root else "",
            },
            "output_schema": self.output_schema,
            "stop_conditions": list(self.stop_conditions),
        }


@dataclass
class AgentOutcome:
    status: AgentRunStatus
    steps: list[AgentStep]
    proposal: Optional[Proposal] = None
    report: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    gate_outcome: Optional[Any] = None
    # E2c: {bucket, rule_id, reason_code, evidence} for a non-frozen exit.
    classification: dict[str, Any] = field(default_factory=dict)


class ProbeTools:
    """Typed tools. The absence of a verb is a security boundary."""

    def __init__(
        self,
        root: Path,
        proposal_dir: Path,
        *,
        max_output: int = 20000,
        overlay_root: Optional[Path] = None,
    ):
        self.root = root.resolve()
        self.proposal_dir = proposal_dir.resolve()
        self.max_output = max_output
        self.overlay_root = Path(overlay_root).resolve() if overlay_root else None
        self.overlay_base_image = ""
        self.overlay_writes = 0

    def _confine(self, path: str, *, allow_proposal: bool = False) -> Path:
        candidate = (self.root / path.lstrip("/")).resolve()
        allowed_root = self.proposal_dir.parent if allow_proposal else self.root
        if allowed_root not in candidate.parents and candidate != allowed_root:
            raise ToolPolicyError(f"path escapes the probe root: {path!r}")
        return candidate

    def _confine_overlay(self, path: str) -> Path:
        """Resolve a write target inside the overlay zones (§1.2), never the repo."""
        if self.overlay_root is None:
            raise ToolPolicyError(
                "fs.write requires a configured overlay root", code="overlay.zone", path=str(path)
            )
        try:
            return resolve_overlay_path(self.overlay_root, path)
        except OverlayPolicyError as exc:
            raise ToolPolicyError(str(exc), code=exc.code, path=str(path)) from exc

    def write(self, path: str, content: str) -> dict[str, Any]:
        """Add one file to the overlay. The probe repo is never writable."""
        self._confine_overlay(path)
        assert self.overlay_root is not None
        try:
            record = write_overlay_file(
                self.overlay_root,
                path,
                content,
                base_image=self.overlay_base_image,
                writes_used=self.overlay_writes,
            )
        except OverlayPolicyError as exc:
            raise ToolPolicyError(str(exc), code=exc.code, path=str(path)) from exc
        self.overlay_writes += 1
        return record

    def list(self, path: str = ".") -> dict[str, Any]:
        target = self._confine(path)
        if not target.exists():
            raise FileNotFoundError(path)
        entries = []
        for child in sorted(target.iterdir())[:200]:
            entries.append(
                {
                    "name": child.name,
                    "type": "dir" if child.is_dir() else "file",
                    "size": child.stat().st_size if child.is_file() else 0,
                }
            )
        return {"path": path, "entries": entries}

    def read(self, path: str, limit: int = 12000) -> dict[str, Any]:
        target = self._confine(path)
        if target.name.startswith(".env") or target.suffix.lower() in {".pem", ".key", ".p12", ".pfx"} or target.name.startswith("id_rsa"):
            raise ToolPolicyError("secret-bearing files are not readable by the onboarding probe")
        if not target.is_file():
            raise FileNotFoundError(path)
        if target.stat().st_size > 512_000:
            raise ToolPolicyError("file is too large for the probe")
        data = target.read_bytes()[:limit]
        if b"\x00" in data:
            raise ToolPolicyError("binary file refused")
        text = data.decode("utf-8", errors="replace")
        return {
            "path": path,
            "text": text,
            "sha256": sha256_text(text),
            "truncated": target.stat().st_size > limit,
        }

    def stat(self, path: str) -> dict[str, Any]:
        target = self._confine(path)
        if not target.exists():
            raise FileNotFoundError(path)
        return {
            "path": path,
            "is_dir": target.is_dir(),
            "size": target.stat().st_size,
            "mode": oct(target.stat().st_mode & 0o777),
        }

    def shell(self, command: str, timeout: int = 30) -> dict[str, Any]:
        stripped = command.strip()
        if not stripped:
            raise ToolPolicyError("empty command")
        lowered = stripped.lower()
        for pattern in DENIED_PATTERNS:
            if pattern in lowered:
                raise ToolPolicyError(f"command denied by policy: {pattern!r}")
        if any(token in stripped for token in (">", "<", "|", ";", "&&", "||", "$(", "`", "\n")):
            raise ToolPolicyError("shell metacharacters and command chaining are denied in the probe")
        if not any(stripped == prefix or stripped.startswith(prefix + " ") or stripped.startswith(prefix)
                   for prefix in SAFE_COMMAND_PREFIXES):
            raise ToolPolicyError(
                "command is not on the allowlist; the onboarding probe is deny-by-default"
            )
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.proposal_dir / "home"),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
        }
        try:
            proc = subprocess.run(
                ["/bin/bash", "-lc", stripped],
                cwd=str(self.root),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout,
                stdin=subprocess.DEVNULL,
            )
        except subprocess.TimeoutExpired as exc:
            raise ToolPolicyError(f"command timed out after {timeout}s") from exc
        output = (proc.stdout + proc.stderr)[: self.max_output]
        return {"command": stripped, "exit_code": proc.returncode, "output": output}

    def git_clone(self, url: str, commit: str = "") -> dict[str, Any]:
        if not re.match(r"^https://(github\.com|gitlab\.com)/", url):
            raise ToolPolicyError("git.clone is limited to public GitHub/GitLab HTTPS URLs")
        destination = self.proposal_dir / "repo"
        if destination.exists():
            return {"status": "already_cloned", "path": str(destination)}
        destination.parent.mkdir(parents=True, exist_ok=True)
        command = ["git", "clone", "--depth", "1", url, str(destination)]
        proc = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
        if proc.returncode != 0:
            return {"status": "failed", "error": proc.stderr[-1000:]}
        if commit:
            checkout = subprocess.run(
                ["git", "checkout", commit], cwd=destination, capture_output=True, text=True, check=False
            )
            return {"status": "ok" if checkout.returncode == 0 else "failed",
                    "path": str(destination), "error": checkout.stderr[-500:]}
        return {"status": "ok", "path": str(destination)}

    def git_diff(self) -> dict[str, Any]:
        return self.shell("git diff --stat")

    def http_get(self, url: str) -> dict[str, Any]:
        parsed = re.match(r"^https://([^/]+)(/.*)?$", url)
        if not parsed or not any(
            parsed.group(1) == host or parsed.group(1).endswith("." + host) for host in HTTP_ALLOWLIST
        ):
            raise ToolPolicyError("http.get is limited to the documentation allowlist")
        request = urllib.request.Request(url, headers={"User-Agent": "benchy-onboarding/1.0"})
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                payload = response.read(200_000)
        except (urllib.error.URLError, TimeoutError) as exc:
            return {"status": "error", "error": str(exc)}
        return {"status": "ok", "bytes": len(payload), "text": payload.decode("utf-8", errors="replace")[:20000]}


class OnboardingAgent:
    def __init__(
        self,
        *,
        inventory: Inventory,
        source: dict[str, str],
        spec: Optional[AgentSpec] = None,
        on_step: Optional[Callable[[AgentStep], None]] = None,
        benchmark_family: str = "terminal-bench",
        harness_family: str = "",
        assistant: Optional[SetupAssistant] = None,
        assistant_info: Optional[dict[str, Any]] = None,
        probe_root: Optional[Path] = None,
        gate_runner: Optional[Callable[[dict[str, Any]], Any]] = None,
        artifacts: Any = None,
    ):
        self.inventory = inventory
        self.source = dict(source)
        self.spec = spec or AgentSpec()
        self.benchmark_family = benchmark_family or "terminal-bench"
        self.harness_family = harness_family or inventory.harness_family
        self.bench_rules = benchmark_rules(self.benchmark_family)
        self.harness_rules = harness_rules(self.harness_family)
        self.assistant = assistant
        self.assistant_info = dict(assistant_info or {})
        self.gate_runner = gate_runner
        self.probe_root = Path(probe_root) if probe_root else Path(inventory.root).parent / ".benchy-probe"
        self.probe_root.mkdir(parents=True, exist_ok=True)
        # §1.1: the overlay root is a sibling of the probe repo, never inside it.
        overlay_root = (
            Path(self.spec.overlay_root)
            if self.spec.overlay_root is not None
            else self.probe_root / "overlay"
        ).resolve()
        assert not overlay_root.is_relative_to(
            Path(inventory.root).resolve()
        ), "overlay_root must not live inside the harness clone"
        self.spec = replace(self.spec, overlay_root=overlay_root)
        self.artifacts = artifacts
        self.tools = ProbeTools(
            Path(inventory.root), self.probe_root / "proposal", overlay_root=overlay_root
        )
        self.tools.overlay_base_image = probe_base_image(self.inventory)
        self.assistant_dir = self.probe_root / "assistant"
        self.steps: list[AgentStep] = []
        self._seen: dict[str, int] = {}
        self._tool_calls = 0
        self._started = now()
        self._on_step = on_step
        self._evidence: list[str] = []
        self._report: dict[str, Any] = {}
        self._initial_tree_hash = ""
        self._assistant_calls = 0
        self._assistant_prompt_tokens = 0
        self._assistant_completion_tokens = 0
        self._assistant_cost = 0.0
        self._assistant_trace: list[dict[str, Any]] = []
        self._gate_attempts: list[dict[str, Any]] = []
        self._command_rounds = 0
        # E2c: the bounded repair loop's state (§3.1/§3.4).
        self._repair_log: list[dict[str, Any]] = []
        self._last_failures: list[dict[str, Any]] = []
        self._setup_started = now()
        # E2-writer: path -> sha256 of the bytes last written for it, so a
        # repeated repair round never burns a second write or trips the
        # repeated-call stop.
        self._overlay_written: dict[str, str] = {}
        # Content-free form of the last overlay refusal set, for the fallback
        # reason: the detailed messages stay in the prompt, never in the trace.
        self._overlay_trace_errors: list[str] = []

    # -- trace ------------------------------------------------------------

    def _record(
        self,
        kind: str,
        name: str,
        *,
        input: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        status: str = "ok",
        duration_s: float = 0.0,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> AgentStep:
        step = AgentStep(
            index=len(self.steps) + 1,
            kind=kind,
            name=name,
            input=dict(input or {}),
            output=dict(output or {}),
            status=status,
            duration_s=duration_s,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
        )
        self.steps.append(step)
        if self._on_step is not None:
            try:
                self._on_step(step)
            except Exception:  # noqa: BLE001
                pass
        return step

    def _assistant_label(self) -> str:
        if self.assistant is None:
            return "deterministic-scanner"
        label = getattr(self.assistant, "label", "")
        if callable(label):
            try:
                label = label()
            except Exception:  # noqa: BLE001
                label = ""
        if label:
            return str(label)
        kind = str(getattr(self.assistant, "kind", "assistant") or "assistant")
        model = str(getattr(self.assistant, "model", "") or "")
        return f"{kind}:{model}" if model else kind

    def _guard(self, tool: str, payload: dict[str, Any]) -> None:
        if tool in DENIED_TOOLS:
            raise ToolPolicyError(f"tool is not in the spec: {tool}")
        if tool not in self.spec.tools or tool not in ALLOWED_TOOLS:
            raise ToolPolicyError(f"tool is not in the spec: {tool}")
        if tool == "fs.write" and self.spec.overlay_root is None:
            # Defence in depth (§1.2 layer 1): no overlay root, no write tool.
            raise ToolPolicyError(
                "fs.write requires an overlay root", code="overlay.zone", path=str(payload.get("path", ""))
            )
        if len(self.steps) >= self.spec.budgets.max_steps:
            raise BudgetExhausted("max_steps reached")
        if self._tool_calls >= self.spec.budgets.max_tool_calls:
            raise BudgetExhausted("max_tool_calls reached")
        key = sha256_json({"tool": tool, "input": payload})
        self._seen[key] = self._seen.get(key, 0) + 1
        if self._seen[key] > 2:
            raise ToolPolicyError("repeated identical tool call; stopping the episode")
        if now() - self._started > self.spec.budgets.max_wall_clock_s:
            raise BudgetExhausted("max_wall_clock_s reached")

    def call(self, tool: str, **kwargs: Any) -> dict[str, Any]:
        self._guard(tool, kwargs)
        self._tool_calls += 1
        started = time.time()
        handler = {
            "fs.list": lambda: self.tools.list(kwargs.get("path", ".")),
            "fs.read": lambda: self.tools.read(kwargs.get("path", "README.md")),
            "fs.stat": lambda: self.tools.stat(kwargs.get("path", ".")),
            "fs.write": lambda: self.tools.write(
                str(kwargs.get("path", "")), kwargs.get("content", "")
            ),
            "shell.run": lambda: self.tools.shell(kwargs.get("command", ""), int(kwargs.get("timeout", 30))),
            "git.clone": lambda: self.tools.git_clone(kwargs.get("url", ""), kwargs.get("commit", "")),
            "git.diff": lambda: self.tools.git_diff(),
            "http.get": lambda: self.tools.http_get(kwargs.get("url", "")),
        }.get(tool)
        if handler is None:
            raise ToolPolicyError(f"unknown tool: {tool}")
        try:
            result = handler()
            status = "ok"
        except Exception as exc:
            result = {"error": str(exc)}
            status = "error"
            # Trust invariant 5: a refusal on a content-bearing call comes back at
            # us as an exception that may echo the authored bytes (rule 10 names
            # the first instruction it read). The trace keeps the code, the length
            # and a hash — never the text.
            failure: dict[str, Any] = {"error": str(exc)[:400]}
            if "content" in kwargs:
                failure = {
                    "error_code": str(getattr(exc, "code", "") or type(exc).__name__),
                    "error_chars": len(str(exc)),
                    "error_sha256": sha256_text(str(exc)),
                }
            self._record(
                "tool",
                tool,
                input={k: v for k, v in kwargs.items() if k not in {"command", "content"}},
                output=failure,
                status=bounded_status(status),
                duration_s=time.time() - started,
            )
            raise
        # Trust invariant 5: caller-supplied bytes never land in the trace. Only
        # their hash and length are evidence, whether they are a shell command or
        # an assistant-authored overlay file.
        output: dict[str, Any] = {"bytes": len(canonical_json(result)), "status": status}
        if "content" in kwargs:
            content = str(kwargs.get("content") or "")
            output["content_sha256"] = sha256_text(content)
            output["content_bytes"] = len(content.encode("utf-8"))
        self._record(
            "tool",
            tool,
            input={
                k: ("<command>" if k == "command" else "<content>" if k == "content" else v)
                for k, v in kwargs.items()
            },
            output=output,
            status="ok",
            duration_s=time.time() - started,
        )
        if "sha256" in result:
            self._evidence.append(str(result["sha256"]))
        return result

    # -- run --------------------------------------------------------------

    def run(self) -> AgentOutcome:
        try:
            listing = self.call("fs.list", path=".")
            self._record("decision", "inventory", output={"entries": len(listing.get("entries") or [])})
            for name in ("README.md", "AGENTS.md", "pyproject.toml", "package.json"):
                path = Path(self.inventory.root) / name
                if path.exists():
                    try:
                        self.call("fs.read", path=name)
                    except Exception:
                        pass
            # Run a version/help command when the manifest candidate supports it.
            if self.inventory.harness_family == "demo-harness":
                try:
                    self.call("shell.run", command="python --version")
                except Exception:
                    pass
            baseline = propose_manifest(self.inventory, self.source)
            probe_metadata = ((baseline.get("manifest") or {}).get("metadata") or {}).get("probe") or {}
            self.tools.overlay_base_image = str(probe_metadata.get("base_image") or "")
            self._record(
                "decision",
                "rules",
                output={
                    "benchmark_family": self.bench_rules.family,
                    "verifier_mode": self.bench_rules.verifier_mode,
                    "harness_family": self.harness_rules.family,
                    "assistant": self._assistant_label(),
                },
            )
            if self.assistant is None:
                return self._deterministic_outcome(baseline)
            return self._assistant_run(baseline)
        except _GateRunnerFailure as exc:
            self._record("error", "gate_runner_failure", output={"reason": str(exc)}, status="error")
            raise (exc.__cause__ or exc)
        except _AssistantRepoMutation as exc:
            self._record("error", "assistant.repo_mutation", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.BLOCKED,
                steps=self.steps,
                error=str(exc),
                report={"status": "blocked", "reason": str(exc), "assistant": self._assistant_report(used=True)},
            )
        except BudgetExhausted as exc:
            self._record("budget", "budget_exhausted", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.BUDGET_EXHAUSTED,
                steps=self.steps,
                error=str(exc),
                report={"status": "budget_exhausted", "reason": str(exc), "assistant": self._assistant_report(used=False)},
            )
        except ToolPolicyError as exc:
            self._record("error", "unsafe_action", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.BLOCKED,
                steps=self.steps,
                error=str(exc),
                report={"status": "blocked", "reason": str(exc), "assistant": self._assistant_report(used=False)},
            )
        except Exception as exc:  # noqa: BLE001 - agent failure is contained
            self._record("error", "agent_failure", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.FAILED,
                steps=self.steps,
                error=f"{type(exc).__name__}: {exc}",
                report={"status": "failed", "reason": str(exc), "assistant": self._assistant_report(used=False)},
            )

    # -- deterministic path ----------------------------------------------

    def _deterministic_outcome(
        self, baseline: dict[str, Any], *, fallback_reason: str = ""
    ) -> AgentOutcome:
        assistant = self._assistant_report(used=False, fallback=fallback_reason)
        rules = self._rules_report()
        if baseline.get("unsupported"):
            return self._unsupported_outcome(
                str(baseline.get("reason") or "unsupported harness"),
                baseline=baseline,
                assistant=assistant,
                rules=rules,
                status=AgentRunStatus.BLOCKED,
            )
        manifest = baseline["manifest"]
        self._record(
            "proposal",
            "manifest.propose",
            input={"name": manifest.get("name"), "proposer": "deterministic-scanner"},
            output={
                "manifest_id": manifest.get("manifest_id"),
                "confidence": baseline["confidence"],
                "unresolved": baseline["unresolved"],
            },
        )
        payload = {
            "manifest": manifest,
            "inventory": baseline.get("inventory"),
            "confidence": baseline["confidence"],
            "unresolved": baseline["unresolved"],
            "rationale": baseline["rationale"],
            "assistant": assistant,
            "rules": rules,
            "comparison": {
                "fallback_used": bool(fallback_reason),
                "same_as_baseline": True,
                "diff_count": 0,
                "changed_fields": [],
                "assistant_confidence": None,
                "baseline_confidence": float(baseline["confidence"]),
            },
        }
        proposal_obj = Proposal(
            proposal_id=new_id("prop"),
            agent_run_id="",
            kind="HARNESS_MANIFEST",
            payload=payload,
            confidence=float(baseline["confidence"]),
            evidence=list(self._evidence),
            unresolved=list(baseline["unresolved"]),
            idempotency_key=sha256_json(payload)[:24],
        )
        self._report = {
            "status": "proposed",
            "confidence": baseline["confidence"],
            "unresolved": baseline["unresolved"],
            "rationale": baseline["rationale"],
            "inventory": baseline.get("inventory"),
            "assistant": assistant,
            "rules": rules,
            "comparison": payload["comparison"],
            "gate_attempts": self._gate_attempts,
        }
        self._record("decision", "report.finish", output={"status": "proposed", "proposer": "deterministic-scanner"})
        return AgentOutcome(
            status=AgentRunStatus.SUCCEEDED,
            steps=self.steps,
            proposal=proposal_obj,
            report=self._report,
        )

    # -- assistant path ---------------------------------------------------

    def _assistant_run(self, baseline: dict[str, Any]) -> AgentOutcome:
        assert self.assistant is not None
        self._initial_tree_hash = self._tree_hash()
        self._record(
            "decision",
            "assistant.selected",
            output=self._assistant_report(used=True),
        )
        repairs = 0
        observations: list[dict[str, Any]] = []
        prior_manifest: dict[str, Any] | None = None
        failures: list[dict[str, Any]] = []
        validation_errors: list[str] = []
        prompt = self._assistant_prompt(
            baseline=baseline,
            attempt=0,
            prior_manifest=None,
            failures=[],
            validation_errors=[],
            observations=[],
        )
        while True:
            try:
                response = self._assistant_call(prompt, attempt=repairs)
            except BudgetExhausted as exc:
                # The agent-level wall-clock/budget guard is a hard stop.
                raise exc
            except Exception as exc:  # noqa: BLE001 - an assistant failure is contained
                return self._fallback(
                    baseline,
                    f"assistant failed: {type(exc).__name__}: {exc}",
                )
            self._assert_repo_unchanged()
            if not response.ok:
                return self._fallback(
                    baseline,
                    f"assistant {response.status}: {response.error or 'no usable proposal'}",
                )
            parsed = response.parsed
            if parsed.get("unsupported"):
                reason = str(parsed.get("reason") or "assistant marked the harness unsupported")
                return self._unsupported_outcome(
                    reason,
                    baseline=baseline,
                    assistant=self._assistant_report(used=True),
                    rules=self._rules_report(),
                    status=AgentRunStatus.BLOCKED,
                    assistant_reason=parsed,
                )
            commands = parsed.get("commands")
            if commands and not parsed.get("manifest"):
                if self._command_rounds >= MAX_COMMAND_ROUNDS:
                    return self._fallback(baseline, "assistant requested more than one command round")
                self._command_rounds += 1
                try:
                    observations = self._run_assistant_commands(commands)
                except ToolPolicyError as exc:
                    return self._fallback(
                        baseline, f"assistant proposed a denied probe command: {exc}"
                    )
                prompt = self._assistant_prompt(
                    baseline=baseline,
                    attempt=repairs,
                    prior_manifest=None,
                    failures=[],
                    validation_errors=[],
                    observations=observations,
                )
                continue

            # Assistant-authored overlay files are applied *before* the manifest
            # is normalized, so ``_bind_overlay`` sees them and derives the digest
            # in the same round as the gate run.
            overlay_errors = self._apply_assistant_overlay(parsed, repair=repairs > 0)
            if overlay_errors:
                if repairs >= MAX_REPAIR_ITERATIONS:
                    # The fallback reason is traced and lands in the report, so it
                    # names the refusal codes, never the refused bytes.
                    return self._fallback(
                        baseline,
                        "overlay channel refused: "
                        + "; ".join(self._overlay_trace_errors[:5] or ["see the repair log"]),
                    )
                repairs += 1
                prompt = self._assistant_prompt(
                    baseline=baseline,
                    attempt=repairs,
                    prior_manifest=None,
                    failures=[],
                    validation_errors=overlay_errors,
                    observations=observations,
                )
                continue

            manifest, errors = self._normalize_manifest(parsed.get("manifest"), baseline)
            if errors:
                self._record(
                    "decision",
                    "manifest.invalid",
                    output={"errors": errors[:10]},
                    status="error",
                )
                if repairs >= MAX_REPAIR_ITERATIONS:
                    return self._fallback(
                        baseline,
                        "assistant manifest failed schema/policy validation after repairs: "
                        + "; ".join(errors[:5]),
                    )
                repairs += 1
                validation_errors = errors
                prompt = self._assistant_prompt(
                    baseline=baseline,
                    attempt=repairs,
                    prior_manifest=manifest,
                    failures=[],
                    validation_errors=validation_errors,
                    observations=observations,
                )
                continue

            self._assert_repo_unchanged()
            if self.gate_runner is None:
                return self._proposal_outcome(
                    manifest=manifest,
                    parsed=parsed,
                    baseline=baseline,
                    gates=None,
                    passed=None,
                    repairs=repairs,
                )
            gate_started = time.time()
            gate_outcome = self._run_gates(manifest, attempt=repairs)
            attempt = len(self._gate_attempts) - 1
            passed = _gate_passed(gate_outcome)
            failures = _gate_failures(gate_outcome)
            if passed:
                self._last_failures = []
                return self._proposal_outcome(
                    manifest=manifest,
                    parsed=parsed,
                    baseline=baseline,
                    gates=gate_outcome,
                    passed=True,
                    repairs=repairs,
                )
            # §3.1/§3.3: the table decides; the counter increments on this gate
            # run, so a classification that stops the loop never burns one.
            decision = decide(
                failures,
                budget=self._budget(manifest),
                attempt=attempt,
                writes=self.tools.overlay_writes,
                elapsed_s=now() - self._setup_started,
                attempt_s=time.time() - gate_started,
            )
            self._log_repair_attempt(
                attempt=attempt,
                decision=decision,
                gate_runs=len(self._gate_attempts),
                failing_after=failures,
            )
            if decision.stop:
                return self._classification_outcome(
                    manifest=manifest,
                    gates=gate_outcome,
                    decision=decision,
                    parsed=parsed,
                    baseline=baseline,
                    repairs=repairs,
                )
            if decision.classification.action == RAISE_APPLIED_BUDGET:
                manifest = _raise_applied_budget(manifest or {})
            repairs += 1
            prior_manifest = manifest
            validation_errors = []
            prompt = self._assistant_prompt(
                baseline=baseline,
                attempt=repairs,
                prior_manifest=prior_manifest,
                failures=failures,
                validation_errors=[],
                observations=observations,
            )

    def _assistant_call(self, prompt: str, *, attempt: int) -> AssistantResponse:
        if len(self.steps) >= self.spec.budgets.max_steps:
            raise BudgetExhausted("max_steps reached before assistant call")
        if now() - self._started > self.spec.budgets.max_wall_clock_s:
            raise BudgetExhausted("max_wall_clock_s reached before assistant call")
        if self._assistant_prompt_tokens + self._assistant_completion_tokens >= self.spec.budgets.max_tokens:
            raise BudgetExhausted("max_tokens reached before assistant call")
        assert self.assistant is not None
        self.assistant_dir.mkdir(parents=True, exist_ok=True)
        context_inventory = self.inventory.to_dict()
        context_inventory["root"] = "<probe>/repo"
        context_source = dict(self.source)
        if not str(context_source.get("repo_url", "")).startswith(("https://", "http://")):
            context_source["repo_url"] = "<local-checkout>"
        else:
            context_source["repo_url"] = redact_url(str(context_source["repo_url"]))
        request = AssistantRequest(
            prompt=prompt,
            system=(
                "You are a bounded environment-setup agent for Benchy. You inspect a repository "
                "inventory and benchmark/harness rules, then return one JSON proposal. You never "
                "write the repository, never read secrets or gold material, and never claim that "
                "gates passed. Return exactly one JSON object; no prose outside the JSON."
            ),
            context={"inventory": context_inventory, "source": context_source},
            workdir=str(self.assistant_dir / f"attempt-{attempt}"),
            attempt=attempt,
        )
        started = time.time()
        response = self.assistant.propose(request)
        if isinstance(response, dict):
            response = AssistantResponse(
                status="ok",
                text=canonical_json(response),
                parsed=dict(response),
                prompt_tokens=0,
                completion_tokens=0,
            )
        self._assistant_calls += 1
        self._assistant_prompt_tokens += response.prompt_tokens
        self._assistant_completion_tokens += response.completion_tokens
        self._assistant_cost += response.cost_usd
        self._assistant_trace.append(response.trace)
        if (
            self._assistant_prompt_tokens + self._assistant_completion_tokens
            > self.spec.budgets.max_tokens
        ):
            raise BudgetExhausted("assistant token budget reached")
        if self._assistant_cost > self.spec.budgets.max_cost_usd:
            raise BudgetExhausted("assistant cost budget reached")
        # Trust invariant 5: assistant-authored overlay bytes never land in the
        # trace. The excerpt drops them and keeps their hashes as the evidence.
        # The mask keys on the *key*, not on the shape the channel accepts: a
        # reply that sends one object where the array belongs is refused before
        # a byte is written, but it is still an assistant-authored reply and an
        # unmasked excerpt would hand its text to the step.
        #
        # The excerpt is derived from ``parsed``, never sliced from the reply
        # text. A reply that parses is not necessarily a JSON reply:
        # ``parse_setup_payload`` decodes the first object it finds, so prose
        # around that object is reply text the parser never read. Slicing the
        # text would carry it into the step; ``response_sha`` still carries the
        # raw reply's identity, so nothing diagnostic is lost.
        parsed = response.parsed or {}
        if not response.text:
            # Nothing was answered; the failure arms keep an empty excerpt.
            excerpt_text = ""
        elif not parsed:
            # An unparsable reply has no key to mask and no shape to check, and
            # its raw text is exactly what the mask exists to withhold: the
            # model chose every byte of it. Keep a content-free record instead.
            # The step already carries ``response_sha`` and ``error``; a hash
            # and a length are all an excerpt of unread text can honestly add.
            excerpt_text = canonical_json(
                {
                    "unparsed_reply_chars": len(response.text),
                    "unparsed_reply_sha256": sha256_text(response.text),
                }
            )
        elif "overlay" in parsed:
            excerpt_text = canonical_json(
                {
                    **{k: v for k, v in parsed.items() if k != "overlay"},
                    "overlay": _masked_overlay(parsed["overlay"]),
                }
            )[:4000]
        else:
            # Only the bytes the parser read: the proposal the run actually
            # used, and none of the reply's prose around it.
            excerpt_text = canonical_json(parsed)[:4000]
        output = {
            "status": response.status,
            "error": redact_secrets(response.error)[:600],
            "prompt_tokens": response.prompt_tokens,
            "completion_tokens": response.completion_tokens,
            "cost_usd": response.cost_usd,
            "response_sha": sha256_text(response.text) if response.text else "",
            "response_excerpt": redact_secrets(excerpt_text),
            "manifest_name": ((response.parsed or {}).get("manifest") or {}).get("name", ""),
            "unsupported": bool((response.parsed or {}).get("unsupported")),
        }
        self._record(
            "assistant",
            f"{getattr(self.assistant, 'kind', 'assistant')}.propose",
            input={"attempt": attempt, "prompt_sha": sha256_text(prompt), "prompt_chars": len(prompt)},
            output=output,
            status="ok" if response.ok else "error",
            duration_s=time.time() - started,
            prompt_tokens=response.prompt_tokens,
            completion_tokens=response.completion_tokens,
            cost_usd=response.cost_usd,
        )
        if response.text:
            self._evidence.append(sha256_text(response.text))
        return response

    def _assistant_prompt(
        self,
        *,
        baseline: dict[str, Any],
        attempt: int,
        prior_manifest: dict[str, Any] | None,
        failures: list[dict[str, Any]],
        validation_errors: list[str],
        observations: list[dict[str, Any]],
    ) -> str:
        context = rules_context(
            benchmark_family=self.benchmark_family,
            harness_family=self.harness_family,
        )
        key_files = {
            name: text[:1500]
            for name, text in self.inventory.key_files.items()
            if name in {
                "README.md", "README.rst", "README", "AGENTS.md", "pyproject.toml",
                "package.json", "setup.py", "setup.cfg", "requirements.txt",
                "Dockerfile", "Makefile", "Cargo.toml", "go.mod", "LICENSE",
            }
        }
        baseline_manifest = baseline.get("manifest") if isinstance(baseline, dict) else None
        inventory_payload = self.inventory.to_dict()
        # The assistant gets repository-relative context, not the host path of
        # the probe copy; CLI cwd is a separate scratch directory.
        inventory_payload["root"] = "<probe>/repo"
        source_payload = dict(self.source)
        if not str(source_payload.get("repo_url", "")).startswith(("https://", "http://")):
            source_payload["repo_url"] = "<local-checkout>"
        else:
            source_payload["repo_url"] = redact_url(str(source_payload["repo_url"]))
        if isinstance(baseline_manifest, dict):
            baseline_manifest = json.loads(json.dumps(baseline_manifest))
            if isinstance(baseline_manifest.get("source"), dict):
                baseline_manifest["source"]["repo_url"] = source_payload["repo_url"]
        context_payload = {
            "task": "propose one HarnessManifest draft for the selected benchmark and harness family",
            "attempt": attempt,
            "max_repair_iterations": MAX_REPAIR_ITERATIONS,
            "source": source_payload,
            "inventory": inventory_payload,
            "key_file_excerpts": key_files,
            "baseline_manifest": baseline_manifest,
            "baseline_unsupported_reason": baseline.get("reason") if baseline.get("unsupported") else "",
            "prior_manifest": prior_manifest,
            "gate_failures": failures,
            "validation_errors": validation_errors,
            "probe_observations": observations,
            "response_schema": context["response_schema"],
        }
        lines = [
            "BENCHY ENVIRONMENT SETUP PROPOSAL",
            "",
            "You are proposing a harness manifest for a benchmark run. The repository is a",
            "read-only probe copy; the deterministic baseline below is a safe starting point,",
            "not a answer key. The gates are the only authority: do not claim they passed.",
            "",
            "HARD SAFETY CONSTRAINTS",
            "- Never edit the repository, task files, tests, verifiers, or gold material.",
            "- Never propose reading secrets, .env files, SSH keys, /proc, /sys, the Docker socket,",
            "  cloud metadata, or control-plane credentials.",
            "- Never propose GUI automation. If no headless CLI/SDK is documented, return",
            '  {"unsupported": true, "reason": "..."} instead of inventing a command.',
            "- Use only the placeholders {instruction}, {model}, {base_url}, {api_key}, {max_steps},",
            "  {workdir}, {task_dir} in entrypoint.command_template.",
            "- Pin installs to an exact version or the checked-in source commit; never latest/main.",
            "",
        ]
        if self.spec.overlay_root is not None:
            lines.extend(
                [
                    "OVERLAY WRITE (repair rounds only)",
                    '- "overlay" is accepted only on a repair round, after a gate run has failed; on the',
                    "  first attempt the manifest is evaluated alone and any overlay is ignored.",
                    "- Three zones only: \"Dockerfile\", \"context/**\" (recorded in the overlay digest,",
                    "  no image effect in v1) and \"runtime/**\" (mounted read-only at",
                    "  /opt/benchy-overlay and exported as BENCHY_OVERLAY_DIR).",
                    "- \"Dockerfile\" must be exactly 'FROM <manifest.metadata.probe.base_image>' followed by",
                    "  at most one package-manager RUN (pip, pip3, python -m pip, npm, npx, apt-get, apk,",
                    "  uv, go, cargo, bundle). No shell metacharacters, chaining, redirection or",
                    "  substitution inside that RUN.",
                    "- At most 8 files and 12 KiB of content per response; no secret-bearing file names.",
                    "- Never send metadata.overlay or a digest: the runtime computes it from the files.",
                    "- When gate_failures name a setup defect (missing module/binary, unusable entrypoint,",
                    "  non-reproducible build), repair it with overlay files.",
                    "",
                ]
            )
        lines.extend(
            [
                "BENCHMARK RULES",
                context["benchmark_prompt"],
                "",
                "HARNESS FAMILY RULES",
                context["harness_prompt"],
                "",
                "REPOSITORY CONTEXT (trusted source identity; never invent or change it)",
                json.dumps(context_payload, indent=2, sort_keys=True, default=str)[:60000],
                "",
                'Return exactly one JSON object of the form {"manifest": {...}, "confidence": 0-1,',
                '"unresolved": [...], "rationale": "..."} or {"unsupported": true, "reason": "..."}.',
                'You may return {"commands": ["safe read-only command", ...]} once before the manifest.',
                'On a repair round you may also return "overlay": [{"path": "...", "content": "..."}]',
                "to repair a setup defect.",
                "Do not include markdown fences, commentary, or a manifest id/content hash/status;",
                "Benchy assigns identity and only gates/freeze can set status.",
            ]
        )
        if attempt:
            lines.extend(
                [
                    "",
                    "REPAIR ITERATION",
                    "The previous proposal did not pass. Address the failing gates or validation",
                    "errors directly. Keep the same trusted source and do not weaken safety rules.",
                ]
            )
        return "\n".join(lines)

    def _run_assistant_commands(self, commands: Any) -> list[dict[str, Any]]:
        if not isinstance(commands, list):
            raise ToolPolicyError("assistant commands must be a list")
        observations: list[dict[str, Any]] = []
        for command in commands[:MAX_COMMANDS_PER_ROUND]:
            if not isinstance(command, str):
                raise ToolPolicyError("assistant command must be a string")
            result = self.call("shell.run", command=command)
            observations.append(
                {
                    "command": command,
                    "exit_code": result.get("exit_code"),
                    "output": str(result.get("output") or "")[:4000],
                }
            )
        return observations

    def _run_gates(self, manifest: dict[str, Any], *, attempt: int) -> Any:
        assert self.gate_runner is not None
        started = time.time()
        try:
            outcome = self.gate_runner(manifest)
        except Exception as exc:  # keep the service's gate error semantics
            self._record(
                "gate",
                "gates.run",
                input={"attempt": attempt},
                output={"error": f"{type(exc).__name__}: {exc}"[:2000]},
                status="error",
                duration_s=time.time() - started,
            )
            raise _GateRunnerFailure(str(exc)) from exc
        checks = _gate_checks(outcome)
        passed = _gate_passed(outcome)
        failures = _gate_failures(outcome)
        attempt_record = {
            "attempt": attempt,
            "verdict": _gate_verdict(outcome),
            "passed": passed,
            "failed_gates": [item["gate"] for item in failures],
        }
        self._gate_attempts.append(attempt_record)
        self._record(
            "gate",
            "gates.run",
            input={"attempt": attempt},
            output={
                **attempt_record,
                "checks": [
                    {
                        "gate": _check_attr(check, "gate_id", _check_attr(check, "id", "")),
                        "required": bool(_check_attr(check, "required", True)),
                        "status": _check_attr(check, "status", "fail"),
                        "detail": str(_check_attr(check, "detail", ""))[:500],
                        "evidence": _check_attr(check, "evidence", ""),
                    }
                    for check in checks
                ],
            },
            status="ok" if passed else "error",
            duration_s=time.time() - started,
        )
        return outcome

    # -- bounded repair loop (§3) ------------------------------------------

    def _budget(self, manifest: Mapping[str, Any] | None) -> dict[str, Any]:
        return budget_from_manifest(manifest or {}).to_dict()

    def _log_repair_attempt(
        self,
        *,
        attempt: int,
        decision: RepairDecision,
        gate_runs: int,
        failing_after: list[dict[str, Any]],
    ) -> dict[str, Any]:
        entry = _repair_log_entry(
            attempt=attempt,
            decision=decision,
            gate_runs=gate_runs,
            failing_before=self._last_failures,
            failing_after=failing_after,
            overlay_root=self.tools.overlay_root,
        )
        self._repair_log.append(entry)
        self._last_failures = list(failing_after)
        return entry

    def _persist_repair_log(self) -> None:
        if self.artifacts is None or not self._repair_log:
            return
        try:
            self.artifacts.put_json(
                [dict(entry) for entry in self._repair_log],
                name="overlay-repair-log.json",
            )
        except Exception as exc:  # noqa: BLE001 - evidence failure is recorded
            self._record(
                "error",
                "repair.log_persist",
                output={"reason": redact_secrets(str(exc))[:600]},
                status="error",
            )

    def _classification_outcome(
        self,
        *,
        manifest: Mapping[str, Any] | None,
        gates: Any,
        decision: RepairDecision,
        parsed: dict[str, Any],
        baseline: dict[str, Any],
        repairs: int,
    ) -> AgentOutcome:
        outcome = self._proposal_outcome(
            manifest=dict(manifest or {}),
            parsed=parsed,
            baseline=baseline,
            gates=gates,
            passed=False,
            repairs=repairs,
        )
        classification = decision.as_dict()
        classification["evidence"] = {
            **classification["evidence"],
            "last_failing_gates": _failure_pairs(_gate_failures(gates)),
        }
        outcome.report["classification"] = classification
        outcome.report["repair_log"] = [dict(entry) for entry in self._repair_log]
        outcome.report["status"] = (
            "unsupported" if decision.status == "UNSUPPORTED" else "blocked"
        )
        outcome.classification = classification
        self._persist_repair_log()
        return outcome

    # -- proposal construction -------------------------------------------

    def _apply_assistant_overlay(self, parsed: dict[str, Any], *, repair: bool) -> list[str]:
        """Write one bounded assistant-authored overlay through ``fs.write``.

        ``repair`` is ``repairs > 0`` at the call site: attempt 0 stays
        manifest-only (§3.1). A shape or size violation is returned as prompt
        text, never raised as a policy breach; a ``ToolPolicyError`` from one file
        is collected and the remaining files are still attempted. Only
        ``BudgetExhausted`` keeps its hard-stop semantics.
        """
        raw = parsed.get("overlay")
        self._overlay_trace_errors = []
        if raw is None or raw == []:
            return []
        if not repair:
            entries = raw if isinstance(raw, list) else []
            self._record(
                "decision",
                "overlay.ignored",
                output={
                    "reason": "an overlay is accepted only on a repair round; attempt 0 is manifest-only",
                    "files": [
                        {"path": str(item.get("path")), "sha256": sha256_text(str(item.get("content") or ""))}
                        for item in entries[:MAX_OVERLAY_FILES_PER_RESPONSE]
                        if isinstance(item, dict)
                    ],
                },
            )
            return []

        entries, errors = self._overlay_entries(raw)
        # ``errors`` is prompt feedback: the assistant must see why its bytes were
        # refused so the repair round can fix them, and a prompt is never traced.
        # ``trace_errors`` is what lands in the step: the code and the path only.
        trace_errors: list[str] = list(errors)
        self._overlay_trace_errors = trace_errors
        files: list[dict[str, Any]] = []
        if not errors:
            for entry in entries:
                path, content = entry["path"], entry["content"]
                digest = sha256_text(content)
                if self._overlay_written.get(path) == digest:
                    files.append(
                        {"path": path, "sha256": digest, "bytes": len(content.encode("utf-8")), "status": "unchanged"}
                    )
                    continue
                try:
                    record = self.call("fs.write", path=path, content=content)
                except BudgetExhausted:
                    raise  # a hard stop keeps its semantics
                except ToolPolicyError as exc:
                    # The exception message may quote the authored bytes (rule 10
                    # names the first instruction it read), so it goes to the
                    # prompt and never to the trace.
                    code = str(getattr(exc, "code", "") or "overlay.refused")
                    errors.append(f"{path}: {code}: {exc}")
                    trace_errors.append(f"{path}: {code}")
                    files.append(
                        {
                            "path": path,
                            "sha256": digest,
                            "bytes": len(content.encode("utf-8")),
                            "status": "refused",
                            "error_code": code,
                        }
                    )
                    continue
                written = str(record.get("path") or path)
                written_digest = str(record.get("sha256") or digest)
                self._overlay_written[path] = written_digest
                files.append(
                    {
                        "path": written,
                        "sha256": written_digest,
                        "bytes": int(record.get("bytes") or len(content.encode("utf-8"))),
                        "status": "written",
                    }
                )
        self._record(
            "decision",
            "overlay.apply",
            output={"files": files, "writes": self.tools.overlay_writes, "errors": trace_errors[:10]},
            status="ok" if not errors else "error",
        )
        return errors

    def _overlay_entries(self, raw: Any) -> tuple[list[dict[str, str]], list[str]]:
        """Shape-check ``overlay`` without trusting it (§3.1 response bound)."""
        if not isinstance(raw, list):
            return [], ["overlay must be a list of {path, content} objects"]
        if len(raw) > MAX_OVERLAY_FILES_PER_RESPONSE:
            return [], [
                f"overlay refused: at most {MAX_OVERLAY_FILES_PER_RESPONSE} files per response, got {len(raw)}"
            ]
        entries: list[dict[str, str]] = []
        for index, item in enumerate(raw):
            if not isinstance(item, dict):
                return [], [f"overlay[{index}] must be an object with a path and a content string"]
            path, content = item.get("path"), item.get("content")
            if not isinstance(path, str) or not path.strip() or not isinstance(content, str):
                return [], [f"overlay[{index}] needs a non-empty path string and a string content"]
            entries.append({"path": path, "content": content})
        total = sum(len(entry["content"].encode("utf-8")) for entry in entries)
        if total > MAX_OVERLAY_BYTES_PER_RESPONSE:
            return [], [
                "overlay refused: at most "
                f"{MAX_OVERLAY_BYTES_PER_RESPONSE} bytes of content per response, got {total}"
            ]
        return entries, []

    def _normalize_manifest(
        self, draft: Any, baseline: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[str]]:
        if not isinstance(draft, dict) or not draft:
            return None, ["manifest must be a non-empty object"]
        base = baseline.get("manifest") if isinstance(baseline, dict) and baseline.get("manifest") else {}
        merged = _deep_merge(base, draft)
        # Identity, status, and source are never assistant-controlled.
        for key in ("manifest_id", "content_hash", "status", "frozen_at", "created_at"):
            merged.pop(key, None)
        merged["source"] = dict(self.source)
        metadata = merged.get("metadata")
        if metadata is None:
            metadata = {}
        if not isinstance(metadata, dict):
            return None, ["metadata must be an object"]
        metadata = _deep_merge(
            (base.get("metadata") if isinstance(base.get("metadata"), dict) else {}),
            metadata,
        )
        metadata["provenance"] = "setup assistant + deterministic baseline"
        metadata["assistant"] = {
            "kind": getattr(self.assistant, "kind", "unknown"),
            "model": getattr(self.assistant, "model", ""),
            "calls": self._assistant_calls,
        }
        self._bind_overlay(metadata)
        merged["metadata"] = metadata
        if len(canonical_json(metadata)) > 64_000:
            return None, ["metadata is too large"]
        errors = _manifest_policy_errors(merged)
        if errors:
            return None, errors
        from evalops.contracts.harness import HarnessManifest

        try:
            canonical = HarnessManifest.from_dict(merged)
        except Exception as exc:  # contract errors are actionable repair text
            return None, [str(exc)]
        return canonical.to_dict(), []

    def _bind_overlay(self, metadata: dict[str, Any]) -> None:
        """Recompute the overlay digest at propose time; never trust a declared one."""
        root = self.tools.overlay_root
        files = overlay_files(root) if root is not None else []
        declared = metadata.get("overlay")
        supplied = str((declared or {}).get("digest") or "") if isinstance(declared, dict) else ""
        computed = overlay_digest(root) if files and root is not None else ""
        if supplied and supplied != computed:
            raise ToolPolicyError(
                "overlay.digest_mismatch: the runtime computed "
                f"{computed or '<no overlay>'}, the proposal declared {supplied}",
                code="overlay.digest_mismatch",
            )
        if not computed:
            metadata.pop("overlay", None)
            return
        assert root is not None
        probe = metadata.get("probe") if isinstance(metadata.get("probe"), dict) else {}
        base_image = str((probe or {}).get("base_image") or self.tools.overlay_base_image or "")
        try:
            block = overlay_metadata(root, base_image=base_image)
            if self.artifacts is not None:
                store_overlay(self.artifacts, root)
        except OverlayPolicyError as exc:
            raise ToolPolicyError(str(exc), code=exc.code) from exc
        metadata["overlay"] = block

    def _proposal_outcome(
        self,
        *,
        manifest: dict[str, Any],
        parsed: dict[str, Any],
        baseline: dict[str, Any],
        gates: Any,
        passed: Optional[bool],
        repairs: int,
    ) -> AgentOutcome:
        assistant = self._assistant_report(used=True, repairs=repairs)
        rules = self._rules_report()
        raw_confidence = parsed.get("confidence")
        try:
            confidence = float(raw_confidence) if raw_confidence is not None else float(
                baseline.get("confidence") or 0.5
            )
        except (TypeError, ValueError):
            confidence = float(baseline.get("confidence") or 0.5)
        confidence = max(0.0, min(1.0, confidence))
        raw_unresolved = parsed.get("unresolved")
        if isinstance(raw_unresolved, list):
            unresolved = [str(item) for item in raw_unresolved if isinstance(item, str)]
        elif isinstance(raw_unresolved, str) and raw_unresolved.strip():
            unresolved = [raw_unresolved]
        else:
            unresolved = []
        if passed is False:
            confidence = min(confidence, 0.5)
            failed = [item["gate"] for item in _gate_failures(gates)]
            unresolved.append("gate failures remain after repair: " + ", ".join(failed))
        rationale = str(
            parsed.get("rationale")
            or f"Assistant proposed a manifest for {self.bench_rules.family} using {self.harness_rules.family} rules."
        )
        payload = {
            "manifest": manifest,
            "inventory": self.inventory.to_dict(),
            "confidence": confidence,
            "unresolved": unresolved,
            "rationale": rationale,
            "assistant": assistant,
            "rules": rules,
            "comparison": self._manifest_comparison(
                manifest, baseline, confidence=confidence
            ),
        }
        proposal_obj = Proposal(
            proposal_id=new_id("prop"),
            agent_run_id="",
            kind="HARNESS_MANIFEST",
            payload=payload,
            confidence=confidence,
            evidence=list(self._evidence),
            unresolved=unresolved,
            idempotency_key=sha256_json(payload)[:24],
        )
        self._report = {
            "status": "proposed" if passed is not False else "gates_failed",
            "confidence": confidence,
            "unresolved": unresolved,
            "rationale": rationale,
            "inventory": self.inventory.to_dict(),
            "assistant": assistant,
            "rules": rules,
            "comparison": payload["comparison"],
            "gate_attempts": self._gate_attempts,
            "repair_log": [dict(entry) for entry in self._repair_log],
            "gate_verdict": _gate_verdict(gates) if gates is not None else "",
        }
        self._record(
            "proposal",
            "manifest.propose",
            input={
                "name": manifest.get("name"),
                "proposer": f"assistant:{getattr(self.assistant, 'kind', 'unknown')}",
                "attempts": repairs + 1,
            },
            output={
                "manifest_id": manifest.get("manifest_id"),
                "confidence": confidence,
                "unresolved": unresolved,
                "gates_passed": passed,
            },
            status="ok" if passed is not False else "error",
        )
        self._record(
            "decision",
            "report.finish",
            output={
                "status": self._report["status"],
                "proposer": f"assistant:{getattr(self.assistant, 'kind', 'unknown')}",
            },
        )
        if passed is not False:
            self._persist_repair_log()
        return AgentOutcome(
            status=AgentRunStatus.SUCCEEDED,
            steps=self.steps,
            proposal=proposal_obj,
            report=self._report,
            gate_outcome=gates,
            prompt_tokens=self._assistant_prompt_tokens,
            completion_tokens=self._assistant_completion_tokens,
            cost_usd=self._assistant_cost,
        )

    def _fallback(self, baseline: dict[str, Any], reason: str) -> AgentOutcome:
        self._record(
            "decision",
            "assistant.fallback",
            output={"reason": reason[:1000], "assistant": self._assistant_label() if self.assistant else ""},
            status="error",
        )
        outcome = self._deterministic_outcome(baseline, fallback_reason=reason)
        outcome.prompt_tokens = self._assistant_prompt_tokens
        outcome.completion_tokens = self._assistant_completion_tokens
        outcome.cost_usd = self._assistant_cost
        return outcome

    def _unsupported_outcome(
        self,
        reason: str,
        *,
        baseline: dict[str, Any],
        assistant: dict[str, Any],
        rules: dict[str, Any],
        status: AgentRunStatus,
        assistant_reason: dict[str, Any] | None = None,
    ) -> AgentOutcome:
        payload = {
            "unsupported": True,
            "reason": reason,
            "inventory": baseline.get("inventory", self.inventory.to_dict()),
            "assistant": assistant,
            "rules": rules,
        }
        if assistant_reason:
            payload["assistant_response"] = {
                key: assistant_reason.get(key)
                for key in ("confidence", "unresolved", "rationale")
                if assistant_reason.get(key) is not None
            }
        proposal_obj = Proposal(
            proposal_id=new_id("prop"),
            agent_run_id="",
            kind="HARNESS_MANIFEST",
            payload=payload,
            confidence=0.0,
            evidence=list(self._evidence),
            unresolved=[reason],
            idempotency_key=sha256_json(payload)[:24],
        )
        self._record(
            "proposal",
            "manifest.propose",
            output={"unsupported": True, "reason": reason},
            status="blocked",
        )
        self._report = {
            "status": "unsupported",
            "reason": reason,
            "inventory": baseline.get("inventory", self.inventory.to_dict()),
            "assistant": assistant,
            "rules": rules,
        }
        return AgentOutcome(
            status=status,
            steps=self.steps,
            proposal=proposal_obj,
            report=self._report,
        )

    # -- reporting helpers ------------------------------------------------

    def _manifest_comparison(
        self,
        manifest: dict[str, Any],
        baseline: dict[str, Any],
        *,
        confidence: Optional[float] = None,
    ) -> dict[str, Any]:
        base_manifest = (
            baseline.get("manifest")
            if isinstance(baseline, dict) and isinstance(baseline.get("manifest"), dict)
            else {}
        )
        changed: list[str] = []
        for path in _COMPARISON_FIELDS:
            left = _dig(base_manifest, path)
            right = _dig(manifest, path)
            if left != right:
                changed.append(path)
        base_confidence = baseline.get("confidence") if isinstance(baseline, dict) else None
        try:
            base_confidence_value = float(base_confidence) if base_confidence is not None else None
        except (TypeError, ValueError):
            base_confidence_value = None
        return {
            "fallback_used": False,
            "same_as_baseline": not changed,
            "diff_count": len(changed),
            "changed_fields": changed[:24],
            "assistant_confidence": confidence,
            "baseline_confidence": base_confidence_value,
            "assistant_version": str(manifest.get("version") or ""),
            "baseline_version": str(base_manifest.get("version") or ""),
        }

    def _rules_report(self) -> dict[str, Any]:
        return {
            "benchmark": self.bench_rules.to_dict(),
            "harness": self.harness_rules.to_dict(),
        }

    def _assistant_report(
        self,
        *,
        used: bool,
        fallback: str = "",
        repairs: int = 0,
    ) -> dict[str, Any]:
        info = dict(self.assistant_info)
        if not info:
            info = {
                "kind": getattr(self.assistant, "kind", "deterministic") if self.assistant else "deterministic",
                "model": getattr(self.assistant, "model", "") if self.assistant else "",
                "label": self._assistant_label(),
            }
        info.update(
            {
                "used": bool(used),
                "attempts": self._assistant_calls,
                "repairs": repairs,
                "fallback": fallback,
                "prompt_tokens": self._assistant_prompt_tokens,
                "completion_tokens": self._assistant_completion_tokens,
                "cost_usd": round(self._assistant_cost, 6),
                "calls": self._assistant_trace[-5:],
            }
        )
        return info

    def _tree_hash(self) -> str:
        try:
            return hash_tree(Path(self.inventory.root))
        except Exception:  # noqa: BLE001 - hashing is evidence, not a reason to crash
            return ""

    def _assert_repo_unchanged(self) -> None:
        if not self._initial_tree_hash:
            return
        current = self._tree_hash()
        if current and current != self._initial_tree_hash:
            raise _AssistantRepoMutation(
                "the assistant modified the probe repository; manifest proposal rejected"
            )


class _AssistantRepoMutation(RuntimeError):
    pass


def _gate_checks(gate_outcome: Any) -> list[Any]:
    if isinstance(gate_outcome, Mapping):
        return list(gate_outcome.get("checks") or [])
    return list(getattr(gate_outcome, "checks", []) or [])


def _gate_verdict(gate_outcome: Any) -> str:
    if isinstance(gate_outcome, Mapping):
        return str(gate_outcome.get("verdict") or "")
    return str(getattr(gate_outcome, "verdict", "") or "")


def _gate_passed(gate_outcome: Any) -> bool:
    if isinstance(gate_outcome, Mapping):
        if "passed" in gate_outcome:
            return bool(gate_outcome.get("passed"))
        checks = _gate_checks(gate_outcome)
        return _gate_verdict(gate_outcome) == "pass" and all(
            str(_check_attr(check, "status", "fail")) == "pass"
            for check in checks
            if bool(_check_attr(check, "required", True))
        )
    value = getattr(gate_outcome, "passed", None)
    if isinstance(value, bool):
        return value
    return _gate_verdict(gate_outcome) == "pass" and all(
        str(_check_attr(check, "status", "fail")) == "pass"
        for check in _gate_checks(gate_outcome)
        if bool(_check_attr(check, "required", True))
    )


def _check_attr(check: Any, name: str, default: Any = "") -> Any:
    if isinstance(check, Mapping):
        return check.get(name, default)
    return getattr(check, name, default)


def _gate_failures(gate_outcome: Any) -> list[dict[str, Any]]:
    if isinstance(gate_outcome, Mapping):
        logs = gate_outcome.get("logs") or {}
    else:
        logs = getattr(gate_outcome, "logs", {}) or {}
    failures = []
    for check in _gate_checks(gate_outcome):
        required = bool(_check_attr(check, "required", True))
        status = str(_check_attr(check, "status", "fail"))
        if required and status != "pass":
            gate_id = str(_check_attr(check, "gate_id", _check_attr(check, "id", "")))
            failures.append(
                {
                    "gate": gate_id,
                    "status": status,
                    "detail": str(_check_attr(check, "detail", ""))[:1500],
                    "evidence": _check_attr(check, "evidence", ""),
                    "log": str(logs.get(gate_id, ""))[:3000],
                }
            )
    return failures


def _dig(payload: Any, path: str) -> Any:
    current = payload
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _deep_merge(base: Any, override: Any) -> Any:
    if isinstance(base, dict) and isinstance(override, dict):
        merged = dict(base)
        for key, value in override.items():
            merged[key] = _deep_merge(merged.get(key), value) if key in merged else value
        return merged
    return override


def _masked_overlay(raw: Any) -> Any:
    """Content-free stand-in for an assistant ``overlay`` value (trust invariant 5).

    A list keeps one ``{path, content_sha256}`` record per entry — the same
    evidence the overlay channel reports. Any other shape is refused by
    ``_overlay_entries`` before it is read as files, so it has no per-entry
    evidence to keep and collapses to a single placeholder: the reply's bytes
    are the thing being withheld, whatever shape they arrived in.
    """
    if not isinstance(raw, list):
        return "<masked>"
    return [
        {
            "path": str(item.get("path")),
            "content_sha256": sha256_text(str(item.get("content") or "")),
        }
        for item in raw
        if isinstance(item, dict)
    ]


def _manifest_policy_errors(manifest: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    version = str(manifest.get("version") or "")
    if not _VERSION_RE.fullmatch(version) or version.lower() in {"latest", "main", "master", "head", "0.0.0"}:
        errors.append(
            "version must be an exact checked-in/package version, not latest/main/master/0.0.0"
        )
    install = manifest.get("install") or {}
    entry = manifest.get("entrypoint") or {}
    if not isinstance(install, dict) or not isinstance(entry, dict):
        return errors + ["install and entrypoint must be objects"]
    command_template = str(entry.get("command_template") or "")
    if "{instruction}" not in command_template:
        errors.append("entrypoint.command_template must include the {instruction} placeholder")
    commands = [
        ("install.command", str(install.get("command") or "")),
        ("entrypoint.command_template", command_template),
        ("health.version_command", str((manifest.get("health") or {}).get("version_command") or "")),
    ]
    for where, command in commands:
        for pattern, label in _FORBIDDEN_MANIFEST_COMMANDS:
            if command and pattern.search(command):
                errors.append(f"{where}: {label} is not allowed in an onboarding manifest")
        if command and re.search(r"[\r\n;]|&&|\|\|", command):
            errors.append(f"{where}: command chaining is not allowed; use one command plus workdir")
    if install.get("kind") != "none" and not str(install.get("command") or "").strip():
        errors.append("install.command is required unless install.kind is 'none'")
    env = entry.get("env") or {}
    if not isinstance(env, dict):
        errors.append("entrypoint.env must be an object")
    else:
        for key, value in env.items():
            text = str(value)
            for pattern in _SECRET_VALUE_PATTERNS:
                if pattern.search(text):
                    errors.append(f"entrypoint.env[{key}] contains a literal credential")
                    break
    artifacts = manifest.get("artifacts") or {}
    collect = artifacts.get("collect") if isinstance(artifacts, dict) else []
    if not collect:
        errors.append("artifacts.collect must declare at least one workspace artifact")
    for index, spec in enumerate(collect or []):
        path = str((spec or {}).get("path") or "")
        if not path:
            errors.append(f"artifacts.collect[{index}].path is empty")
        elif ".." in Path(path).parts:
            errors.append(f"artifacts.collect[{index}].path escapes the workspace")
        elif path.startswith("/") and not path.startswith("/workspace"):
            errors.append(f"artifacts.collect[{index}].path must be inside /workspace")
    headless = manifest.get("headless") or {}
    if not isinstance(headless, dict):
        errors.append("headless must be an object")
    else:
        if headless.get("stdin") not in {"closed", "empty"}:
            errors.append("headless.stdin must be closed or empty")
        if bool(headless.get("tty")):
            errors.append("headless.tty must be false")
    caps = manifest.get("capabilities") or {}
    resources = manifest.get("resources") or {}
    try:
        if int(caps.get("timeout_s") or 0) <= 0:
            errors.append("capabilities.timeout_s must be positive")
        if int(caps.get("timeout_s") or 0) > 7200:
            errors.append("capabilities.timeout_s is unreasonably large (max 7200)")
        if int(caps.get("max_steps") or 0) > 1000:
            errors.append("capabilities.max_steps is unreasonably large (max 1000)")
        if not 0.0 <= float(caps.get("temperature", 0.0)) <= 2.0:
            errors.append("capabilities.temperature must be between 0 and 2")
        allowlist = caps.get("tool_allowlist", [])
        if not isinstance(allowlist, list) or any(
            not str(tool).strip() for tool in allowlist
        ):
            errors.append("capabilities.tool_allowlist must be a list of non-empty tool names")
        if float(resources.get("cpus") or 0) <= 0 or float(resources.get("cpus") or 0) > 64:
            errors.append("resources.cpus must be between 0 and 64")
        if int(resources.get("memory_mb") or 0) <= 0 or int(resources.get("memory_mb") or 0) > 262_144:
            errors.append("resources.memory_mb must be between 0 and 262144")
        if int(resources.get("disk_mb") or 0) > 1_048_576:
            errors.append("resources.disk_mb is unreasonably large (max 1048576)")
    except (TypeError, ValueError):
        errors.append("capabilities/resources must contain numbers")
    metadata = manifest.get("metadata") or {}
    probe = metadata.get("probe") if isinstance(metadata, dict) else {}
    image = str((probe or {}).get("base_image") or "")
    if image and not _IMAGE_RE.fullmatch(image):
        errors.append("metadata.probe.base_image is not a plain container image reference")
    return errors


def bounded_status(status: str) -> str:
    return "error" if status == "error" else status


# -- E2c: repair audit trail and the standalone bounded loop ---------------


def _failure_pairs(failures: Iterable[Mapping[str, Any]]) -> list[dict[str, str]]:
    pairs = []
    for failure in failures or ():
        pairs.append(
            {
                "name": str(failure.get("gate") or failure.get("name") or ""),
                "detail": redact_secrets(str(failure.get("detail") or ""))[:_REPAIR_DETAIL_LIMIT],
            }
        )
    return pairs


def _repair_log_entry(
    *,
    attempt: int,
    decision: RepairDecision | None,
    gate_runs: int,
    failing_before: Iterable[Mapping[str, Any]],
    failing_after: Iterable[Mapping[str, Any]],
    overlay_root: Optional[Path],
    at: float | None = None,
) -> dict[str, Any]:
    """One §3.4 object per attempt: what was decided, written, and observed."""
    applied = decision is not None and not decision.stop
    files: list[dict[str, Any]] = []
    if overlay_root is not None:
        for path in overlay_files(overlay_root):
            try:
                files.append(
                    {
                        "path": path.relative_to(Path(overlay_root)).as_posix(),
                        "sha256": file_digest(path),
                        "bytes": path.stat().st_size,
                    }
                )
            except OSError:  # pragma: no cover - a vanished overlay file
                continue
    return {
        "attempt": int(attempt),
        "rule_id": decision.classification.rule_id if decision is not None else "",
        "bucket": decision.classification.bucket if decision is not None else SETUP_FIXABLE,
        "action": (
            decision.classification.action if applied else "NONE"
        ),
        "files": files,
        "overlay_digest_after": (
            overlay_digest(overlay_root) if overlay_root is not None else ""
        ),
        "gate_runs": int(gate_runs),
        "failing_before": _failure_pairs(failing_before),
        "failing_after": _failure_pairs(failing_after),
        "at": now() if at is None else at,
    }


def _raise_applied_budget(manifest: Mapping[str, Any]) -> dict[str, Any]:
    """§3.2: raise ``applied_*`` to E1c2's derived value. Never a floor."""
    raised = json.loads(canonical_json(dict(manifest or {})))
    derived = derive_budget(raised)
    if derived.floor_source == "unknown":  # never invent a floor
        return raised
    caps = dict(raised.get("capabilities") or {})
    budget = dict(caps.get("budget") or {})
    budget["applied_steps"] = max(
        int(budget.get("applied_steps") or 0), int(derived.applied_steps)
    )
    budget["applied_timeout_s"] = max(
        int(budget.get("applied_timeout_s") or 0), int(derived.applied_timeout_s)
    )
    caps["budget"] = budget
    raised["capabilities"] = caps
    return raised


@dataclass
class RepairOutcome:
    status: str  # FROZEN | UNSUPPORTED | BLOCKED
    classification: dict[str, Any]
    log: list[dict[str, Any]]
    gate_runs: int
    manifest: dict[str, Any]
    gate_outcome: Any = None


class RepairLoop:
    """Bounded repair-first loop over full nine-gate runs (spec §3).

    The table decides the bucket; a human-authored ``propose`` callback may
    apply an ``OVERLAY_WRITE`` (it is the only LLM-bearing seam, and it is never
    called to *classify*). ``RAISE_APPLIED_BUDGET`` is applied here from E1c2's
    derived value. The counter increments on the gate run, never on the write.
    """

    def __init__(
        self,
        gate_runner: Callable[[dict[str, Any]], Any],
        *,
        tools: Any = None,
        artifacts: Any = None,
        max_attempts: int = MAX_ATTEMPTS,
        max_writes: int = MAX_OVERLAY_WRITES,
        setup_budget_s: float = SETUP_PHASE_TIMEOUT_S,
        attempt_timeout_s: float = ATTEMPT_TIMEOUT_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.gate_runner = gate_runner
        self.tools = tools
        self.artifacts = artifacts
        self.max_attempts = int(max_attempts)
        self.max_writes = int(max_writes)
        self.setup_budget_s = float(setup_budget_s)
        self.attempt_timeout_s = float(attempt_timeout_s)
        self.clock = clock
        self.overlay_root = getattr(tools, "overlay_root", None) if tools else None
        self.log: list[dict[str, Any]] = []

    def _writes(self) -> int:
        return int(getattr(self.tools, "overlay_writes", 0) or 0) if self.tools else 0

    def _budget(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        return budget_from_manifest(manifest or {}).to_dict()

    def _finish(
        self,
        status: str,
        classification: dict[str, Any],
        manifest: dict[str, Any],
        gate_outcome: Any,
        gate_runs: int,
    ) -> RepairOutcome:
        if self.artifacts is not None and self.log:
            self.artifacts.put_json(
                [dict(entry) for entry in self.log], name="overlay-repair-log.json"
            )
        return RepairOutcome(
            status=status,
            classification=classification,
            log=[dict(entry) for entry in self.log],
            gate_runs=gate_runs,
            manifest=dict(manifest),
            gate_outcome=gate_outcome,
        )

    def run(
        self,
        manifest: Mapping[str, Any],
        *,
        propose: Optional[Callable[[Any, dict[str, Any], int], Any]] = None,
    ) -> RepairOutcome:
        current = dict(manifest or {})
        previous: list[dict[str, Any]] = []
        last_decision: RepairDecision | None = None
        started = self.clock()
        gate_runs = 0
        while True:
            attempt_started = self.clock()
            gate_outcome = self.gate_runner(current)
            attempt_s = self.clock() - attempt_started
            gate_runs += 1
            failures = _gate_failures(gate_outcome)
            if _gate_passed(gate_outcome):
                self.log.append(
                    _repair_log_entry(
                        attempt=gate_runs - 1,
                        decision=last_decision,
                        gate_runs=gate_runs,
                        failing_before=previous,
                        failing_after=[],
                        overlay_root=self.overlay_root,
                    )
                )
                classification = {
                    "bucket": SETUP_FIXABLE,
                    "rule_id": (
                        last_decision.classification.rule_id if last_decision else ""
                    ),
                    "reason_code": "",
                    "evidence": {},
                }
                return self._finish(
                    "FROZEN", classification, current, gate_outcome, gate_runs
                )
            decision = decide(
                failures,
                budget=self._budget(current),
                attempt=gate_runs - 1,
                writes=self._writes(),
                elapsed_s=self.clock() - started,
                attempt_s=attempt_s,
                max_attempts=self.max_attempts,
                max_writes=self.max_writes,
                setup_budget_s=self.setup_budget_s,
                attempt_timeout_s=self.attempt_timeout_s,
            )
            self.log.append(
                _repair_log_entry(
                    attempt=gate_runs - 1,
                    decision=decision,
                    gate_runs=gate_runs,
                    failing_before=previous,
                    failing_after=failures,
                    overlay_root=self.overlay_root,
                )
            )
            previous = [dict(failure) for failure in failures]
            if decision.stop:
                classification = decision.as_dict()
                classification["evidence"] = {
                    **classification["evidence"],
                    "last_failing_gates": _failure_pairs(failures),
                }
                return self._finish(
                    decision.status, classification, current, gate_outcome, gate_runs
                )
            last_decision = decision
            if decision.classification.action == RAISE_APPLIED_BUDGET:
                current = _raise_applied_budget(current)
            elif propose is not None:
                updated = propose(decision.classification, current, gate_runs)
                if isinstance(updated, Mapping):
                    current = dict(updated)

