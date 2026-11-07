"""Bounded onboarding agent with typed tools and a proposal gate.

The agent can inspect and run safe commands in the probe repository. It cannot
write the repo, read secrets/gold, reach the control plane, or call a tool that
does not exist. Every step is traced and budgeted. The deterministic scanner is
the policy/fallback; an optional model may propose the same typed output, but
only gates decide whether a manifest freezes.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.domain import AgentStep, Proposal
from benchy.hashing import canonical_json, now, sha256_json, sha256_text
from benchy.ids import new_id
from benchy.onboarding.scanner import Inventory, propose_manifest
from benchy.states import AgentRunStatus


ALLOWED_TOOLS = frozenset(
    {
        "fs.list",
        "fs.read",
        "fs.stat",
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
        "fs.write",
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
    "npm --version",
    "node --version",
    "git status",
    "git log",
    "git diff",
    "git rev-parse",
    "git show",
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


class ToolPolicyError(RuntimeError):
    pass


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


class ProbeTools:
    """Typed tools. The absence of a verb is a security boundary."""

    def __init__(self, root: Path, proposal_dir: Path, *, max_output: int = 20000):
        self.root = root.resolve()
        self.proposal_dir = proposal_dir.resolve()
        self.max_output = max_output

    def _confine(self, path: str, *, allow_proposal: bool = False) -> Path:
        candidate = (self.root / path.lstrip("/")).resolve()
        allowed_root = self.proposal_dir.parent if allow_proposal else self.root
        if allowed_root not in candidate.parents and candidate != allowed_root:
            raise ToolPolicyError(f"path escapes the probe root: {path!r}")
        return candidate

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
            "HOME": str(self.proposal_dir.parent / "home"),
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
    ):
        self.inventory = inventory
        self.source = source
        self.spec = spec or AgentSpec()
        self.tools = ProbeTools(Path(inventory.root), Path(inventory.root) / ".benchy-proposal")
        self.steps: list[AgentStep] = []
        self._seen: dict[str, int] = {}
        self._tool_calls = 0
        self._started = now()
        self._on_step = on_step
        self._evidence: list[str] = []
        self._report: dict[str, Any] = {}

    def _record(
        self,
        kind: str,
        name: str,
        *,
        input: dict[str, Any] | None = None,
        output: dict[str, Any] | None = None,
        status: str = "ok",
        duration_s: float = 0.0,
    ) -> AgentStep:
        step = AgentStep(
            index=len(self.steps) + 1,
            kind=kind,
            name=name,
            input=dict(input or {}),
            output=dict(output or {}),
            status=status,
            duration_s=duration_s,
        )
        self.steps.append(step)
        if self._on_step is not None:
            try:
                self._on_step(step)
            except Exception:  # noqa: BLE001
                pass
        return step

    def _guard(self, tool: str, payload: dict[str, Any]) -> None:
        if tool in DENIED_TOOLS:
            raise ToolPolicyError(f"tool is not in the spec: {tool}")
        if tool not in self.spec.tools or tool not in ALLOWED_TOOLS:
            raise ToolPolicyError(f"tool is not in the spec: {tool}")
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
            self._record(
                "tool",
                tool,
                input={k: v for k, v in kwargs.items() if k != "command"},
                output={"error": str(exc)[:400]},
                status=bounded_status(status),
                duration_s=time.time() - started,
            )
            raise
        self._record(
            "tool",
            tool,
            input={k: (v if k != "command" else "<command>") for k, v in kwargs.items()},
            output={"bytes": len(canonical_json(result)), "status": status},
            status="ok",
            duration_s=time.time() - started,
        )
        if "sha256" in result:
            self._evidence.append(str(result["sha256"]))
        return result

    def run(self) -> AgentOutcome:
        try:
            listing = self.call("fs.list", path=".")
            self._record("decision", "inventory", output={"entries": len(listing.get("entries") or [])})
            for name in ("README.md", "pyproject.toml", "package.json", "AGENTS.md"):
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
            proposal = propose_manifest(self.inventory, self.source)
            if proposal.get("unsupported"):
                payload = {
                    "unsupported": True,
                    "reason": proposal["reason"],
                    "inventory": proposal.get("inventory", self.inventory.to_dict()),
                }
                proposal_obj = Proposal(
                    proposal_id=new_id("prop"),
                    agent_run_id="",
                    kind="HARNESS_MANIFEST",
                    payload=payload,
                    confidence=0.0,
                    evidence=list(self._evidence),
                    unresolved=[str(proposal["reason"])],
                    idempotency_key=sha256_json(payload)[:24],
                )
                self._record(
                    "proposal",
                    "manifest.propose",
                    output={"unsupported": True, "reason": proposal["reason"]},
                    status="blocked",
                )
                self._report = {
                    "status": "unsupported",
                    "reason": proposal["reason"],
                    "inventory": self.inventory.to_dict(),
                }
                return AgentOutcome(
                    status=AgentRunStatus.BLOCKED,
                    steps=self.steps,
                    proposal=proposal_obj,
                    report=self._report,
                )
            manifest = proposal["manifest"]
            self._record(
                "proposal",
                "manifest.propose",
                input={"name": manifest.get("name")},
                output={
                    "manifest_id": manifest.get("manifest_id"),
                    "confidence": proposal["confidence"],
                    "unresolved": proposal["unresolved"],
                },
            )
            payload = {
                "manifest": manifest,
                "inventory": proposal.get("inventory"),
                "confidence": proposal["confidence"],
                "unresolved": proposal["unresolved"],
                "rationale": proposal["rationale"],
            }
            proposal_obj = Proposal(
                proposal_id=new_id("prop"),
                agent_run_id="",
                kind="HARNESS_MANIFEST",
                payload=payload,
                confidence=float(proposal["confidence"]),
                evidence=list(self._evidence),
                unresolved=list(proposal["unresolved"]),
                idempotency_key=sha256_json(payload)[:24],
            )
            self._report = {
                "status": "proposed",
                "confidence": proposal["confidence"],
                "unresolved": proposal["unresolved"],
                "rationale": proposal["rationale"],
                "inventory": proposal.get("inventory"),
            }
            self._record("decision", "report.finish", output={"status": "proposed"})
            return AgentOutcome(
                status=AgentRunStatus.SUCCEEDED,
                steps=self.steps,
                proposal=proposal_obj,
                report=self._report,
            )
        except BudgetExhausted as exc:
            self._record("budget", "budget_exhausted", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.BUDGET_EXHAUSTED,
                steps=self.steps,
                error=str(exc),
                report={"status": "budget_exhausted", "reason": str(exc)},
            )
        except ToolPolicyError as exc:
            self._record("error", "unsafe_action", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.BLOCKED,
                steps=self.steps,
                error=str(exc),
                report={"status": "blocked", "reason": str(exc)},
            )
        except Exception as exc:  # noqa: BLE001 - agent failure is contained
            self._record("error", "agent_failure", output={"reason": str(exc)}, status="error")
            return AgentOutcome(
                status=AgentRunStatus.FAILED,
                steps=self.steps,
                error=f"{type(exc).__name__}: {exc}",
                report={"status": "failed", "reason": str(exc)},
            )


class BudgetExhausted(RuntimeError):
    pass


def bounded_status(status: str) -> str:
    return "error" if status == "error" else status
