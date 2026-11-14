"""Setup assistant adapters for the onboarding agent.

The setup assistant is deliberately narrow: it receives a bounded prompt plus
repository inventory, and returns one JSON object proposing a harness manifest
(or a short list of safe read-only commands). It never gets the repository as a
writable worktree, never receives secret environment variables, and cannot run
gates or freeze anything. Gates and the deterministic scanner remain the policy.

Adapters:

- ``claude-code``: ``claude -p --output-format json`` (configurable)
- ``codex``: ``codex exec --sandbox read-only --skip-git-repo-check -``
- ``opencode``: ``opencode run {prompt}``
- ``builtin``: an OpenAI-compatible chat completion with a JSON response shape

The CLI command is configurable through constructor arguments, ``start_scan``
options, or ``BENCHY_SETUP_ASSISTANT_COMMAND``. Placeholders: ``{prompt}``,
``{prompt_file}``, ``{schema_file}``, ``{workdir}``. If ``{prompt}`` is absent,
the prompt is written to stdin. Prompt and schema files always live in a
scratch directory outside the repository.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Optional

from benchy.hashing import sha256_text
from benchy.onboarding.rules import SETUP_RESPONSE_SCHEMA

CLI_KINDS = frozenset({"claude-code", "codex", "opencode"})
SELECTIONS = frozenset({"deterministic", "builtin", *CLI_KINDS})

DEFAULT_CLI_COMMANDS = {
    # Print/headless mode. The prompt is piped on stdin.
    "claude-code": "claude -p --output-format json",
    # `-` tells codex exec to read the prompt from stdin.
    "codex": "codex exec --sandbox read-only --skip-git-repo-check -",
    # `opencode run` accepts the message as arguments; the prompt is one argv item.
    "opencode": "opencode run {prompt}",
}

_SECRET_ENV_PATTERN = re.compile(
    r"(API[_-]?KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE[_-]?KEY|"
    r"ANTHROPIC|OPENAI|OPENROUTER|NVIDIA|AWS|AZURE|GOOGLE)",
    re.IGNORECASE,
)
_SECRET_VALUE_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"\bghp_[A-Za-z0-9]{16,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),
)


class AssistantError(RuntimeError):
    """Base class for a contained assistant failure."""


class AssistantUnavailable(AssistantError):
    """The configured CLI is missing or the endpoint cannot be reached."""


class AssistantBudgetExceeded(AssistantError):
    """Prompt/output/token/time budget was exhausted."""


class AssistantOutputError(AssistantError):
    """The assistant returned text, but not a JSON setup proposal."""


@dataclass
class AssistantLimits:
    timeout_s: int = 120
    max_wall_clock_s: int = 180
    max_output_chars: int = 120_000
    max_prompt_tokens: int = 40_000
    max_completion_tokens: int = 8_000

    def __post_init__(self) -> None:
        if self.timeout_s <= 0:
            raise ValueError("assistant timeout_s must be positive")
        if self.max_wall_clock_s <= 0:
            raise ValueError("assistant max_wall_clock_s must be positive")
        if self.max_output_chars <= 0:
            raise ValueError("assistant max_output_chars must be positive")
        if self.max_prompt_tokens <= 0 or self.max_completion_tokens <= 0:
            raise ValueError("assistant token caps must be positive")

    @classmethod
    def from_options(cls, options: Mapping[str, Any] | None) -> "AssistantLimits":
        options = dict(options or {})

        def _int(key: str, default: int) -> int:
            value = options.get(key)
            return default if value in (None, "") else int(value)

        return cls(
            timeout_s=_int("timeout_s", 120),
            max_wall_clock_s=_int("max_wall_clock_s", 180),
            max_output_chars=_int("max_output_chars", 120_000),
            max_prompt_tokens=_int("max_prompt_tokens", 40_000),
            max_completion_tokens=_int("max_completion_tokens", 8_000),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "timeout_s": self.timeout_s,
            "max_wall_clock_s": self.max_wall_clock_s,
            "max_output_chars": self.max_output_chars,
            "max_prompt_tokens": self.max_prompt_tokens,
            "max_completion_tokens": self.max_completion_tokens,
        }


def estimate_tokens(text: str) -> int:
    return max(1, len(text or "") // 4)


@dataclass
class AssistantRequest:
    prompt: str
    system: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    workdir: str = ""
    attempt: int = 0
    schema: dict[str, Any] = field(default_factory=lambda: SETUP_RESPONSE_SCHEMA)
    # Optional response parser. Setup calls leave this unset and keep the
    # setup-proposal parser. Other bounded assistant features (for example the
    # incident copilot) reuse the same adapters and budgets with their own
    # strict JSON shape.
    parser: Optional[Callable[[str], Optional[dict[str, Any]]]] = None
    invalid_output_error: str = (
        "assistant response did not contain a JSON setup proposal"
    )


@dataclass
class AssistantResponse:
    status: str  # ok | unavailable | budget_exhausted | invalid_output | error
    text: str = ""
    parsed: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    duration_s: float = 0.0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    trace: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok" and bool(self.parsed)

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error": self.error,
            "duration_s": round(self.duration_s, 3),
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "response_sha": sha256_text(self.text) if self.text else "",
        }


class SetupAssistant:
    """Base adapter. Subclasses implement ``_invoke``."""

    kind = "unknown"

    def __init__(
        self,
        *,
        model: str = "",
        limits: Optional[AssistantLimits] = None,
    ):
        self.model = model
        self.limits = limits or AssistantLimits()

    @property
    def label(self) -> str:
        return f"{self.kind}:{self.model}" if self.model else self.kind

    def describe(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "model": self.model,
            "label": self.label,
            "limits": self.limits.to_dict(),
        }

    def available(self) -> bool:
        return True

    def propose(self, request: AssistantRequest) -> AssistantResponse:
        started = time.monotonic()
        prompt = request.prompt or ""
        try:
            if not prompt.strip():
                raise AssistantOutputError("assistant prompt is empty")
            prompt_tokens = estimate_tokens(prompt)
            if prompt_tokens > self.limits.max_prompt_tokens:
                raise AssistantBudgetExceeded(
                    f"prompt budget exceeded: ~{prompt_tokens} tokens > "
                    f"{self.limits.max_prompt_tokens}"
                )
            if not self.available():
                raise AssistantUnavailable(self._unavailable_reason())
            text, usage = self._invoke(request)
            elapsed = time.monotonic() - started
            if elapsed > self.limits.max_wall_clock_s:
                raise AssistantBudgetExceeded(
                    f"assistant wall-clock budget exceeded: {elapsed:.1f}s > "
                    f"{self.limits.max_wall_clock_s}s"
                )
            if len(text) > self.limits.max_output_chars:
                raise AssistantBudgetExceeded(
                    f"assistant output budget exceeded: {len(text)} chars > "
                    f"{self.limits.max_output_chars}"
                )
            completion_tokens = int(usage.get("completion_tokens") or estimate_tokens(text))
            if completion_tokens > self.limits.max_completion_tokens:
                raise AssistantBudgetExceeded(
                    f"assistant completion budget exceeded: {completion_tokens} tokens > "
                    f"{self.limits.max_completion_tokens}"
                )
            try:
                parser = request.parser or parse_setup_payload
                parsed = parser(text)
            except Exception as exc:  # noqa: BLE001 - a bad parser must not crash the caller
                return AssistantResponse(
                    status="invalid_output",
                    text=text[: self.limits.max_output_chars],
                    error=redact_secrets(
                        f"assistant response parser failed: {type(exc).__name__}: {exc}"
                    ),
                    duration_s=time.monotonic() - started,
                    prompt_tokens=int(usage.get("prompt_tokens") or prompt_tokens),
                    completion_tokens=completion_tokens,
                    cost_usd=float(usage.get("cost_usd") or 0.0),
                    trace={
                        **self.describe(),
                        "attempt": request.attempt,
                        "prompt_sha": sha256_text(prompt),
                        "status": "invalid_output",
                    },
                )
            trace = {
                **self.describe(),
                "attempt": request.attempt,
                "prompt_sha": sha256_text(prompt),
                "prompt_chars": len(prompt),
                "prompt_tokens": int(usage.get("prompt_tokens") or prompt_tokens),
                "completion_tokens": completion_tokens,
                "duration_s": round(elapsed, 3),
                "response_sha": sha256_text(text),
                **{k: v for k, v in usage.items() if k not in {"prompt_tokens", "completion_tokens"}},
            }
            if parsed is None:
                return AssistantResponse(
                    status="invalid_output",
                    text=text[: self.limits.max_output_chars],
                    error=request.invalid_output_error
                    or "assistant response did not contain a JSON setup proposal",
                    duration_s=elapsed,
                    prompt_tokens=int(usage.get("prompt_tokens") or prompt_tokens),
                    completion_tokens=completion_tokens,
                    cost_usd=float(usage.get("cost_usd") or 0.0),
                    trace=trace,
                )
            return AssistantResponse(
                status="ok",
                text=text[: self.limits.max_output_chars],
                parsed=parsed,
                duration_s=elapsed,
                prompt_tokens=int(usage.get("prompt_tokens") or prompt_tokens),
                completion_tokens=completion_tokens,
                cost_usd=float(usage.get("cost_usd") or 0.0),
                trace=trace,
            )
        except AssistantBudgetExceeded as exc:
            return self._failure("budget_exhausted", exc, request, started)
        except AssistantUnavailable as exc:
            return self._failure("unavailable", exc, request, started)
        except AssistantOutputError as exc:
            return self._failure("invalid_output", exc, request, started)
        except Exception as exc:  # noqa: BLE001 - adapter failure must be contained
            return self._failure("error", exc, request, started)

    def _failure(
        self,
        status: str,
        exc: Exception,
        request: AssistantRequest,
        started: float,
    ) -> AssistantResponse:
        return AssistantResponse(
            status=status,
            error=redact_secrets(f"{type(exc).__name__}: {exc}"),
            duration_s=time.monotonic() - started,
            trace={
                **self.describe(),
                "attempt": request.attempt,
                "prompt_sha": sha256_text(request.prompt),
                "status": status,
                "error": redact_secrets(f"{type(exc).__name__}: {exc}")[:2000],
            },
        )

    def _unavailable_reason(self) -> str:
        return f"{self.kind} assistant is not available"

    def _invoke(self, request: AssistantRequest) -> tuple[str, dict[str, Any]]:
        raise NotImplementedError


class CliSetupAssistant(SetupAssistant):
    """Run an installed coding-assistant CLI in a scratch directory."""

    kind = "cli"

    def __init__(
        self,
        *,
        kind: str,
        command: str | list[str] | None = None,
        model: str = "",
        limits: Optional[AssistantLimits] = None,
        home: str = "",
        extra_env: Optional[Mapping[str, str]] = None,
    ):
        if kind not in CLI_KINDS:
            raise ValueError(f"unsupported CLI assistant kind: {kind}")
        self.kind = kind
        self.command = command or DEFAULT_CLI_COMMANDS[kind]
        self.home = home
        self.extra_env = dict(extra_env or {})
        for key, value in self.extra_env.items():
            if _SECRET_ENV_PATTERN.search(key):
                raise ValueError(
                    f"assistant env {key!r} looks secret-bearing; CLI assistants must "
                    "use their own auth store, not injected secrets"
                )
            if _looks_like_secret(str(value)):
                raise ValueError(
                    f"assistant env {key!r} contains a literal credential; refusing to pass it"
                )
        super().__init__(model=model, limits=limits)
        self._argv_template = list(command) if isinstance(command, list) else shlex.split(str(command))

    def describe(self) -> dict[str, Any]:
        payload = super().describe()
        payload.update(
            {
                "command": _display_command(self._argv_template),
                "prompt_via": "stdin" if not any("{prompt}" in token for token in self._argv_template) else "argv",
            }
        )
        return payload

    def available(self) -> bool:
        if not self._argv_template:
            return False
        return shutil.which(
            self._argv_template[0], path=os.environ.get("PATH", "/usr/bin:/bin")
        ) is not None

    def _unavailable_reason(self) -> str:
        binary = self._argv_template[0] if self._argv_template else "<empty>"
        return (
            f"{self.kind} CLI is not installed or not on PATH ({binary!r}); "
            f"install it or configure BENCHY_SETUP_ASSISTANT_COMMAND"
        )

    def _invoke(self, request: AssistantRequest) -> tuple[str, dict[str, Any]]:
        scratch = Path(request.workdir or tempfile.mkdtemp(prefix="benchy-assistant-"))
        scratch.mkdir(parents=True, exist_ok=True)
        prompt_file = scratch / "prompt.txt"
        schema_file = scratch / "schema.json"
        prompt_file.write_text(request.prompt, encoding="utf-8")
        schema_file.write_text(
            json.dumps(request.schema or SETUP_RESPONSE_SCHEMA, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        uses_prompt_arg = any("{prompt}" in token for token in self._argv_template)
        argv = [
            _format_token(
                token,
                prompt=request.prompt,
                prompt_file=str(prompt_file),
                schema_file=str(schema_file),
                workdir=str(scratch),
            )
            for token in self._argv_template
        ]
        home = Path(self.home).expanduser() if self.home else scratch / "home"
        tmpdir = scratch / "tmp"
        home.mkdir(parents=True, exist_ok=True)
        tmpdir.mkdir(parents=True, exist_ok=True)
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(home),
            "TMPDIR": str(tmpdir),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "CI": "1",
        }
        env.update(self.extra_env)
        stdout_path = scratch / "stdout.log"
        stderr_path = scratch / "stderr.log"
        started = time.monotonic()
        exit_code = -1
        timed_out = False
        with open(stdout_path, "wb") as stdout, open(stderr_path, "wb") as stderr:
            proc = subprocess.Popen(
                argv,
                cwd=str(scratch),
                env=env,
                stdin=subprocess.PIPE if uses_prompt_arg is False else subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                proc.communicate(
                    input=None if uses_prompt_arg else request.prompt.encode("utf-8"),
                    timeout=self.limits.timeout_s,
                )
            except subprocess.TimeoutExpired:
                timed_out = True
                _kill_process_group(proc)
                proc.wait(timeout=5)
        exit_code = proc.returncode
        elapsed = time.monotonic() - started
        stdout_text = _read_bounded(stdout_path, self.limits.max_output_chars + 1)
        stderr_text = _read_bounded(stderr_path, self.limits.max_output_chars + 1)
        usage = {
            "exit_code": exit_code,
            "command": _display_command(argv),
            "stderr_excerpt": redact_secrets(stderr_text[-4000:]),
            "stdout_excerpt": redact_secrets(stdout_text[:4000]),
            "timed_out": timed_out,
            "duration_s": round(elapsed, 3),
        }
        if timed_out:
            raise AssistantBudgetExceeded(
                f"{self.kind} exceeded the {self.limits.timeout_s}s wall-clock budget"
            )
        if len(stdout_text) > self.limits.max_output_chars:
            raise AssistantBudgetExceeded(
                f"{self.kind} output exceeded {self.limits.max_output_chars} chars"
            )
        if exit_code != 0:
            detail = (stderr_text or stdout_text).strip()[-1200:]
            raise AssistantUnavailable(
                f"{self.kind} exited {exit_code}: {detail or 'no output'}"
            )
        if not stdout_text.strip():
            detail = stderr_text.strip()[-1200:]
            raise AssistantOutputError(
                f"{self.kind} produced no stdout: {detail or 'no output'}"
            )
        return stdout_text, usage


class BuiltinSetupAssistant(SetupAssistant):
    """OpenAI-compatible chat completion with a strict JSON response shape."""

    kind = "builtin"

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        api_key: str = "",
        limits: Optional[AssistantLimits] = None,
        input_per_1m: float = 0.0,
        output_per_1m: float = 0.0,
        extra_headers: Optional[Mapping[str, str]] = None,
    ):
        if not base_url:
            raise ValueError("builtin assistant needs a base_url")
        if not model:
            raise ValueError("builtin assistant needs a model")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.input_per_1m = float(input_per_1m or 0.0)
        self.output_per_1m = float(output_per_1m or 0.0)
        self.extra_headers = {
            str(key): str(value)
            for key, value in (extra_headers or {}).items()
            if not _SECRET_ENV_PATTERN.search(str(key))
        }
        super().__init__(model=model, limits=limits)

    def describe(self) -> dict[str, Any]:
        payload = super().describe()
        payload["base_url"] = redact_url(self.base_url)
        payload["key_present"] = bool(self.api_key)
        return payload

    def _invoke(self, request: AssistantRequest) -> tuple[str, dict[str, Any]]:
        system = request.system or (
            "You are a bounded environment-setup agent. Return only one JSON object; "
            "do not include prose, markdown, or tool calls."
        )
        payload: dict[str, Any] = {
            "model": self.model,
            "temperature": 0,
            "max_tokens": self.limits.max_completion_tokens,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": request.prompt},
            ],
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        headers.update(self.extra_headers)
        url = self.base_url + "/chat/completions"
        started = time.monotonic()
        body, retried = self._post(url, payload, headers)
        elapsed = time.monotonic() - started
        choices = body.get("choices") or []
        if not choices:
            raise AssistantOutputError("assistant endpoint returned no choices")
        message = ((choices[0] or {}).get("message") or {}) if isinstance(choices[0], dict) else {}
        content = message.get("content")
        if isinstance(content, list):
            content = "".join(
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict)
            )
        text = str(content or "")
        usage = {
            "prompt_tokens": int((body.get("usage") or {}).get("prompt_tokens") or 0),
            "completion_tokens": int((body.get("usage") or {}).get("completion_tokens") or 0),
            "duration_s": round(elapsed, 3),
            "response_format_retry": retried,
        }
        if self.input_per_1m or self.output_per_1m:
            usage["cost_usd"] = (
                usage["prompt_tokens"] / 1_000_000 * self.input_per_1m
                + usage["completion_tokens"] / 1_000_000 * self.output_per_1m
            )
        if not text.strip():
            raise AssistantOutputError("assistant endpoint returned empty content")
        return text, usage

    def _post(
        self,
        url: str,
        payload: dict[str, Any],
        headers: dict[str, str],
    ) -> tuple[dict[str, Any], bool]:
        def _request(body: dict[str, Any]) -> dict[str, Any]:
            data = json.dumps(body).encode("utf-8")
            request = urllib.request.Request(url, data=data, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=self.limits.timeout_s) as response:
                    raw = response.read(2_000_000)
            except urllib.error.HTTPError as exc:
                detail = exc.read(4000).decode("utf-8", errors="replace")
                if exc.code == 400 and "response_format" in body and "response_format" in detail.lower():
                    raise _RetryWithoutResponseFormat(detail) from exc
                raise AssistantUnavailable(
                    f"assistant endpoint HTTP {exc.code}: {detail[:1000]}"
                ) from exc
            except (urllib.error.URLError, TimeoutError) as exc:
                raise AssistantUnavailable(
                    f"assistant endpoint unreachable at {redact_url(url)}: {exc}"
                ) from exc
            try:
                decoded = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError as exc:
                raise AssistantOutputError("assistant endpoint returned non-JSON") from exc
            if not isinstance(decoded, dict):
                raise AssistantOutputError("assistant endpoint returned a non-object")
            return decoded

        try:
            return _request(payload), False
        except _RetryWithoutResponseFormat:
            retry = dict(payload)
            retry.pop("response_format", None)
            return _request(retry), True


class ClaudeCodeAssistant(CliSetupAssistant):
    """Claude Code print-mode adapter."""

    def __init__(
        self,
        *,
        command: str | list[str] | None = None,
        model: str = "",
        limits: Optional[AssistantLimits] = None,
        home: str = "",
        extra_env: Optional[Mapping[str, str]] = None,
    ):
        super().__init__(
            kind="claude-code",
            command=command,
            model=model,
            limits=limits,
            home=home,
            extra_env=extra_env,
        )


class CodexAssistant(CliSetupAssistant):
    """Codex ``exec`` adapter."""

    def __init__(
        self,
        *,
        command: str | list[str] | None = None,
        model: str = "",
        limits: Optional[AssistantLimits] = None,
        home: str = "",
        extra_env: Optional[Mapping[str, str]] = None,
    ):
        super().__init__(
            kind="codex",
            command=command,
            model=model,
            limits=limits,
            home=home,
            extra_env=extra_env,
        )


class OpenCodeAssistant(CliSetupAssistant):
    """OpenCode ``run`` adapter."""

    def __init__(
        self,
        *,
        command: str | list[str] | None = None,
        model: str = "",
        limits: Optional[AssistantLimits] = None,
        home: str = "",
        extra_env: Optional[Mapping[str, str]] = None,
    ):
        super().__init__(
            kind="opencode",
            command=command,
            model=model,
            limits=limits,
            home=home,
            extra_env=extra_env,
        )


BuiltinAssistant = BuiltinSetupAssistant


class _RetryWithoutResponseFormat(Exception):
    pass


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------


def parse_setup_payload(text: str) -> Optional[dict[str, Any]]:
    """Extract the first setup-shaped JSON object from assistant text.

    Handles plain JSON, fenced JSON, and CLI envelopes such as Claude Code's
    ``{"type": "result", "result": "<json>"}``. Returns ``None`` when no
    candidate resembles a proposal.
    """
    if not text or not text.strip():
        return None
    decoder = json.JSONDecoder()
    candidates: list[Any] = []
    for block in re.findall(r"```(?:json)?\s*(.*?)```", text, flags=re.DOTALL | re.IGNORECASE):
        try:
            candidates.append(json.loads(block.strip()))
        except json.JSONDecodeError:
            pass
    stripped = text.strip()
    try:
        candidates.append(json.loads(stripped))
    except json.JSONDecodeError:
        pass
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _ = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict):
            candidates.append(candidate)
    for candidate in candidates:
        unwrapped = _unwrap_setup_payload(candidate)
        if unwrapped is not None:
            return unwrapped
    return None


def _unwrap_setup_payload(value: Any, depth: int = 0) -> Optional[dict[str, Any]]:
    if depth > 4 or not isinstance(value, dict):
        return None
    if "unsupported" in value:
        return value
    if "commands" in value and "manifest" not in value:
        return value
    if "manifest" in value:
        return value
    for key in ("result", "content", "text", "message", "output", "response"):
        nested = value.get(key)
        if isinstance(nested, str):
            parsed = parse_setup_payload(nested)
            if parsed is not None:
                return parsed
        elif isinstance(nested, dict):
            parsed = _unwrap_setup_payload(nested, depth + 1)
            if parsed is not None:
                return parsed
    if "install" in value and "entrypoint" in value and ("name" in value or "version" in value):
        return {"manifest": value}
    return None


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def resolve_setup_assistant(
    selection: str | SetupAssistant | None,
    *,
    settings: Any = None,
    store: Any = None,
    project_id: str = "",
    options: Optional[Mapping[str, Any]] = None,
) -> tuple[Optional[SetupAssistant], dict[str, Any]]:
    """Build the selected assistant, or return a deterministic explanation.

    ``selection`` may be an already-constructed assistant (useful for tests),
    a selection name, or ``None``. Configuration is read from explicit options,
    then environment variables, then the project's model endpoint catalog.
    """
    options = dict(options or {})
    if hasattr(selection, "propose"):
        assistant = selection  # type: ignore[assignment]
        describe = getattr(assistant, "describe", None)
        if callable(describe):
            info = dict(describe())
        else:
            kind = str(getattr(assistant, "kind", "custom") or "custom")
            model = str(getattr(assistant, "model", "") or "")
            info = {"kind": kind, "model": model, "label": f"{kind}:{model}" if model else kind}
        available = getattr(assistant, "available", None)
        info.update(
            {
                "selected": info.get("kind", "custom"),
                "available": bool(available()) if callable(available) else True,
            }
        )
        return assistant, info

    kind = str(
        selection
        or options.get("kind")
        or os.environ.get("BENCHY_SETUP_ASSISTANT", "")
        or "deterministic"
    ).strip().lower()
    limits = AssistantLimits.from_options(options)

    if kind in {"", "deterministic", "none", "off", "scanner"}:
        return None, {
            "kind": "deterministic",
            "selected": "deterministic",
            "label": "deterministic-scanner",
            "model": "",
            "available": True,
            "reason": "deterministic scanner selected",
            "limits": limits.to_dict(),
        }

    if kind in CLI_KINDS:
        command = (
            options.get("command")
            or os.environ.get("BENCHY_SETUP_ASSISTANT_COMMAND")
            or DEFAULT_CLI_COMMANDS[kind]
        )
        model = str(options.get("model") or os.environ.get("BENCHY_SETUP_ASSISTANT_MODEL") or "")
        home = str(options.get("home") or os.environ.get("BENCHY_SETUP_ASSISTANT_HOME") or "")
        assistant = CliSetupAssistant(
            kind=kind,
            command=command,
            model=model,
            limits=limits,
            home=home,
        )
        info = assistant.describe()
        info.update(
            {
                "selected": kind,
                "available": assistant.available(),
                "reason": "" if assistant.available() else assistant._unavailable_reason(),
            }
        )
        return assistant, info

    if kind == "builtin":
        return _resolve_builtin(settings, store, project_id, options, limits)

    return None, {
        "kind": kind,
        "selected": kind,
        "label": "deterministic-scanner",
        "model": "",
        "available": False,
        "reason": f"unknown setup assistant {kind!r}; falling back to the deterministic scanner",
        "limits": limits.to_dict(),
    }


def _resolve_builtin(
    settings: Any,
    store: Any,
    project_id: str,
    options: Mapping[str, Any],
    limits: AssistantLimits,
) -> tuple[Optional[SetupAssistant], dict[str, Any]]:
    base_url = str(options.get("base_url") or os.environ.get("BENCHY_SETUP_BASE_URL") or "")
    model = str(
        options.get("model")
        or os.environ.get("BENCHY_SETUP_MODEL")
        or ""
    )
    api_key_ref = str(
        options.get("api_key_ref")
        or os.environ.get("BENCHY_SETUP_API_KEY_REF")
        or "env://BENCHY_SETUP_API_KEY"
    )
    api_key = str(options.get("api_key") or "")
    if not api_key and settings is not None and api_key_ref:
        api_key = settings.api_key_for(api_key_ref)
    endpoint = None
    endpoint_id = str(options.get("endpoint_id") or "")
    if store is not None and (not base_url or not model):
        if endpoint_id:
            try:
                endpoint = store.get_endpoint(endpoint_id)
            except Exception:
                endpoint = None
        else:
            try:
                endpoints = store.list_endpoints() if project_id else store.list_endpoints()
            except Exception:
                endpoints = []
            for candidate in endpoints:
                if str(candidate.provider) == "benchy-fake" or str(candidate.base_url).startswith("fake://"):
                    continue
                if not str(candidate.base_url).startswith(("http://", "https://")):
                    continue
                if not candidate.models:
                    continue
                endpoint = candidate
                break
        if endpoint is not None:
            base_url = base_url or str(endpoint.base_url)
            if not model and endpoint.models:
                model = str(endpoint.models[0].model_id)
            if not api_key and settings is not None:
                api_key = settings.api_key_for(endpoint.api_key_ref)
            pricing = dict(endpoint.pricing or {})
            options = {
                **options,
                "input_per_1m": options.get("input_per_1m", pricing.get("input_per_1m", 0.0)),
                "output_per_1m": options.get("output_per_1m", pricing.get("output_per_1m", 0.0)),
            }
    if not base_url or not model:
        return None, {
            "kind": "builtin",
            "selected": "builtin",
            "label": "deterministic-scanner",
            "model": model,
            "available": False,
            "reason": (
                "builtin assistant is not configured: set BENCHY_SETUP_BASE_URL and "
                "BENCHY_SETUP_MODEL, register an OpenAI-compatible endpoint, or pass "
                "assistant options"
            ),
            "limits": limits.to_dict(),
        }
    assistant = BuiltinSetupAssistant(
        base_url=base_url,
        model=model,
        api_key=api_key,
        limits=limits,
        input_per_1m=float(options.get("input_per_1m") or 0.0),
        output_per_1m=float(options.get("output_per_1m") or 0.0),
    )
    info = assistant.describe()
    info.update({"selected": "builtin", "available": True, "reason": ""})
    return assistant, info


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


def _kill_process_group(proc: subprocess.Popen[Any]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            proc.kill()
        except Exception:
            pass


def _read_bounded(path: Path, limit: int) -> str:
    try:
        with open(path, "rb") as handle:
            return handle.read(max(1, limit)).decode("utf-8", errors="replace")
    except OSError:
        return ""


def _display_command(argv: list[str]) -> str:
    display = []
    for token in argv:
        if "\n" in token or len(token) > 200:
            display.append("<prompt>")
        else:
            display.append(token)
    return " ".join(shlex.quote(token) for token in display)


def _format_token(token: str, **values: str) -> str:
    """Replace only known placeholders; never interpret other braces."""
    result = token
    for key, value in values.items():
        result = result.replace("{" + key + "}", value)
    return result


def _looks_like_secret(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SECRET_VALUE_PATTERNS)


def redact_secrets(text: str) -> str:
    """Best-effort credential scrubbing for traces and error text."""
    result = str(text)
    for pattern in _SECRET_VALUE_PATTERNS:
        result = pattern.sub("<redacted>", result)
    result = re.sub(
        r"(?i)(authorization:\s*bearer\s+)\S+", r"\1<redacted>", result
    )
    result = re.sub(r"(?i)([?&](?:api[_-]?key|token)=)[^&\s]+", r"\1<redacted>", result)
    return result


def redact_url(url: str) -> str:
    return re.sub(r"(https?://)[^/@\s]+@", r"\1<redacted>@", url)


__all__ = [
    "AssistantBudgetExceeded",
    "AssistantError",
    "AssistantLimits",
    "AssistantOutputError",
    "AssistantRequest",
    "AssistantResponse",
    "AssistantUnavailable",
    "BuiltinAssistant",
    "BuiltinSetupAssistant",
    "CLI_KINDS",
    "ClaudeCodeAssistant",
    "CliSetupAssistant",
    "CodexAssistant",
    "DEFAULT_CLI_COMMANDS",
    "OpenCodeAssistant",
    "SELECTIONS",
    "SetupAssistant",
    "estimate_tokens",
    "parse_setup_payload",
    "redact_secrets",
    "redact_url",
    "resolve_setup_assistant",
]
