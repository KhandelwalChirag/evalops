"""Model catalogs: what a provider actually offers, right now.

A benchmark that names a model by memory is a benchmark that rots. Every
OpenAI-compatible provider exposes `GET /v1/models`, so evalops asks the
provider instead of keeping a stale list — and classifies what comes back so
an operator can pick agent-ready models without guessing.

`agent_ready` is the useful filter: a guard model, an embedding model, a
reward model or a parser will happily accept a chat request and then produce
nothing an agent can act on.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Iterable, Optional

# Known provider presets: endpoint, where the key lives, and how to talk to it.
PROVIDERS: dict[str, dict[str, str]] = {
    "nvidia-nim": {
        "base_url": "https://integrate.api.nvidia.com/v1",
        "api_key_env": "NVIDIA_NIM_API_KEY",
        "label": "NVIDIA NIM",
    },
    "openrouter": {
        "base_url": "https://openrouter.ai/api/v1",
        "api_key_env": "OPENROUTER_API_KEY",
        "label": "OpenRouter",
    },
}

# Model families that answer a chat request and can drive a bash-only agent.
_CHAT = re.compile(
    r"(instruct|-it$|chat|chatqa|coder|code-|nemotron|gpt-oss|deepseek|codestral|"
    r"llama-3|llama3|mistral-large|phi-3|granite|jamba|command-r)",
    re.IGNORECASE,
)
_NOT_CHAT = re.compile(
    r"(guard|safety|nemoguard|embed|retriev|rerank|parse|reward|classification|"
    r"vision|vlm|omni|diffusion|transcribe|tokenize)",
    re.IGNORECASE,
)
_CODER = re.compile(r"(coder|codestral|code-|codellama|qwen.*coder|gpt-oss|granite-.*-code)", re.IGNORECASE)
_REASONING = re.compile(r"(reason|thinking|r1|think)", re.IGNORECASE)
_SMALL = re.compile(r"(nano|flash|mini|4b|7b|8b|11b|12b|20b|30b|lite|small)", re.IGNORECASE)


@dataclass
class ModelInfo:
    model_id: str
    provider: str = ""
    tags: list[str] = field(default_factory=list)
    context_length: Optional[int] = None
    live: Optional[bool] = None
    detail: str = ""

    @property
    def agent_ready(self) -> bool:
        return "chat" in self.tags


def classify(model_id: str) -> list[str]:
    """Tags for a model id. Conservative: unknown models get no 'chat' tag."""
    tags: list[str] = []
    if _NOT_CHAT.search(model_id):
        tags.append("non-chat")
    elif _CHAT.search(model_id):
        tags.append("chat")
    if _CODER.search(model_id):
        tags.append("coder")
    if _REASONING.search(model_id):
        tags.append("reasoning")
    if _SMALL.search(model_id):
        tags.append("fast")
    return tags


def fetch_catalog(base_url: str, api_key: str = "", *, timeout: int = 30) -> list[ModelInfo]:
    """Ask a provider which models it has. Returns [] on any failure."""
    url = base_url.rstrip("/") + "/models"
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, json.JSONDecodeError, TimeoutError, OSError):
        return []

    models: list[ModelInfo] = []
    for entry in payload.get("data") or []:
        model_id = entry.get("id")
        if not model_id:
            continue
        models.append(
            ModelInfo(
                model_id=model_id,
                tags=classify(model_id),
                context_length=entry.get("context_length") or entry.get("max_model_len"),
            )
        )
    models.sort(key=lambda m: m.model_id)
    return models


def agent_ready(models: Iterable[ModelInfo]) -> list[ModelInfo]:
    return [m for m in models if m.agent_ready]


def probe_model(
    base_url: str,
    api_key: str,
    model_id: str,
    *,
    timeout: int = 60,
) -> ModelInfo:
    """Send one tiny request to see whether a model answers at all.

    Cheap, and it catches the most common operational surprise: the provider
    lists a model that no longer serves chat completions.
    """
    info = ModelInfo(model_id=model_id, tags=classify(model_id))
    body = json.dumps(
        {
            "model": model_id,
            "messages": [{"role": "user", "content": "Reply with exactly: OK"}],
            "max_tokens": 8,
        }
    ).encode()
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions", data=body, headers=headers
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
        usage = payload.get("usage") or {}
        info.live = True
        info.detail = f"answered in {usage.get('completion_tokens', '?')} tokens"
    except urllib.error.HTTPError as exc:
        info.live = False
        info.detail = f"HTTP {exc.code}: {exc.read().decode('utf-8', 'replace')[:160]}"
    except Exception as exc:  # noqa: BLE001 — a probe must never raise
        info.live = False
        info.detail = f"{type(exc).__name__}: {exc}"
    return info


def provider_preset(name: str) -> dict[str, str]:
    if name not in PROVIDERS:
        raise KeyError(f"unknown provider {name!r}; known: {', '.join(sorted(PROVIDERS))}")
    return PROVIDERS[name]
