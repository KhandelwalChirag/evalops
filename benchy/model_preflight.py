"""Model entitlement and latency preflight.

A benchmark run is only meaningful when the model actually answers. Before a
run starts Benchy proves three things against the configured provider:

1. the provider's ``GET /models`` catalog is reachable and lists the model;
2. a minimal ``POST /chat/completions`` request succeeds;
3. a bounded long request answers inside the testable latency band, with TTFT
   and tokens/second measured from a real (streamed when available) response.
   A reasoning model's ``reasoning_content`` counts as generated output, and a
   200 response with nothing countable is reported as ``unmeasurable`` rather
   than as a slow model.

Entitlement failures are recorded, never disguised as a benchmark result:
``401`` is ``unauthorized``, ``403`` is ``forbidden``, ``404`` is
``not_found``, and a provider that never answers is ``timeout``. The HTTP layer
is injectable so tests are deterministic and no live model call is required.

The result also carries pricing/free-tier metadata that was configured for the
endpoint. Unknown prices stay unknown; a free tier is only claimed when the
configuration says so or the price is explicitly known-zero. The latest probe
is stored on the endpoint (``rate_limits["preflight"]``) so the console and the
next operator can see what was actually observed.
"""

from __future__ import annotations

import json
import socket
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from benchy.config import Settings
from benchy.domain import ModelEndpoint, ModelInfo, ModelRef
from benchy.errors import NotFound
from benchy.store import Store

# A run at or above this many selected tasks is a "full" measurement. Below it
# a run is a subset and may proceed with a recorded warning.
FULL_RUN_TASK_COUNT = 12

# The testable band. A model outside it still answers, but a coding-agent
# benchmark on it mostly measures provider latency, not agent capability.
MIN_TOKENS_PER_SECOND = 2.0
MAX_TTFT_MS = 10_000.0

DEFAULT_TIMEOUT_S = 15.0
LATENCY_TIMEOUT_S = 45.0
MIN_COMPLETION_TOKENS = 8
LATENCY_MAX_TOKENS = 128
LATENCY_PROMPT_CHARS = 4_000

FAILURE_CLASSES = (
    "unauthorized",
    "forbidden",
    "not_found",
    "timeout",
    "unreachable",
    "rate_limited",
    "provider_error",
    "model_not_listed",
    "invalid_response",
    "config_error",
)

# Higher wins when several probes fail: an explicit entitlement refusal is more
# useful than a downstream symptom.
_FAILURE_PRIORITY = {
    "unauthorized": 100,
    "forbidden": 100,
    "not_found": 90,
    "timeout": 80,
    "unreachable": 70,
    "rate_limited": 60,
    "provider_error": 50,
    "config_error": 40,
    "invalid_response": 30,
    "model_not_listed": 20,
}


@dataclass
class TransportResponse:
    """A transport-neutral HTTP response.

    ``first_byte_s`` is time from request start to the first body byte. With a
    streamed response that is TTFT; with a buffered response it is an upper
    bound and the caller records that honestly.
    """

    status: int
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    first_byte_s: Optional[float] = None
    elapsed_s: Optional[float] = None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def json(self) -> dict[str, Any]:
        try:
            payload = json.loads(self.text)
        except (json.JSONDecodeError, ValueError):
            return {}
        return payload if isinstance(payload, dict) else {}


class Transport(Protocol):
    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        stream: bool = False,
    ) -> TransportResponse:  # pragma: no cover - protocol
        ...


class UrllibTransport:
    """The production transport. No retries: a preflight is one honest probe."""

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        stream: bool = False,
    ) -> TransportResponse:
        request = urllib.request.Request(
            url, data=body, method=method, headers=dict(headers or {})
        )
        started = time.perf_counter()
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return TransportResponse(
                status=exc.code,
                body=payload,
                headers={k: v for k, v in exc.headers.items()} if exc.headers else {},
                first_byte_s=time.perf_counter() - started,
                elapsed_s=time.perf_counter() - started,
            )
        try:
            first = response.read(1)
            first_byte_s = time.perf_counter() - started
            rest = response.read()
        finally:
            try:
                response.close()
            except Exception:  # noqa: BLE001 - close must not mask the probe
                pass
        return TransportResponse(
            status=getattr(response, "status", 200) or 200,
            body=first + rest,
            headers={k: v for k, v in response.headers.items()},
            first_byte_s=first_byte_s,
            elapsed_s=time.perf_counter() - started,
        )


@dataclass
class PreflightCheck:
    name: str
    status: str  # pass | warn | fail | skipped
    detail: str
    http_status: Optional[int] = None
    latency_ms: Optional[float] = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "status": self.status,
            "detail": self.detail,
            "http_status": self.http_status,
            "latency_ms": self.latency_ms,
            "metadata": dict(self.metadata),
        }


@dataclass
class PreflightResult:
    model: dict[str, Any]
    verdict: str  # pass | warn | fail
    reason: str
    failure_class: str = ""
    checks: list[PreflightCheck] = field(default_factory=list)
    entitlement: dict[str, Any] = field(default_factory=dict)
    latency: dict[str, Any] = field(default_factory=dict)
    pricing: dict[str, Any] = field(default_factory=dict)
    task_count: int = 0
    full_run: bool = False
    warnings: list[str] = field(default_factory=list)
    below_band: bool = False
    probed_at: float = field(default_factory=time.time)

    @property
    def ok(self) -> bool:
        return self.verdict != "fail"

    def to_dict(self) -> dict[str, Any]:
        return {
            "model": dict(self.model),
            "verdict": self.verdict,
            "ok": self.ok,
            "reason": self.reason,
            "failure_class": self.failure_class,
            "checks": [check.to_dict() for check in self.checks],
            "entitlement": dict(self.entitlement),
            "latency": dict(self.latency),
            "pricing": dict(self.pricing),
            "task_count": self.task_count,
            "full_run": self.full_run,
            "warnings": list(self.warnings),
            "below_band": self.below_band,
            "probed_at": self.probed_at,
        }


def classify_http_status(status: int) -> str:
    if status == 401:
        return "unauthorized"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 429:
        return "rate_limited"
    if status >= 500:
        return "provider_error"
    return "invalid_response"


def classify_exception(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(
            reason
        ).lower():
            return "timeout"
        return "unreachable"
    if "timeout" in type(exc).__name__.lower() or "timed out" in str(exc).lower():
        return "timeout"
    if isinstance(exc, (ConnectionError, OSError)):
        return "unreachable"
    return "unreachable"


def pricing_metadata(pricing: dict[str, Any] | None) -> dict[str, Any]:
    """Pricing/free-tier metadata without inventing numbers.

    ``known`` requires an explicit input price. ``free_tier`` is only reported
    when the source declares it (``free_tier`` or ``tier == "free"``);
    ``known_zero`` is a separate, stronger claim that both prices are known and
    zero. Unknown stays unknown.
    """
    merged = dict(pricing or {})
    known = bool(merged.get("known", False)) and merged.get("input_per_1m") is not None
    raw_free = merged.get("free_tier")
    if raw_free is None and isinstance(merged.get("tier"), str):
        raw_free = merged["tier"].strip().lower() in {"free", "trial"}
    free_tier: Optional[bool] = None if raw_free is None else bool(raw_free)
    input_price = merged.get("input_per_1m")
    output_price = merged.get("output_per_1m")
    known_zero = bool(
        known
        and input_price is not None
        and output_price is not None
        and float(input_price) == 0
        and float(output_price) == 0
    )
    return {
        "known": known,
        "known_zero": known_zero,
        "free_tier": free_tier,
        "free_tier_source": (
            str(merged.get("free_tier_source") or merged.get("source") or "")
            if free_tier is not None
            else ""
        ),
        "source": str(merged.get("source") or "unknown"),
        "currency": str(merged.get("currency") or "USD"),
        "input_per_1m": float(input_price) if known else None,
        "output_per_1m": float(output_price) if known and output_price is not None else None,
        "cached_input_per_1m": (
            float(merged["cached_input_per_1m"])
            if known and merged.get("cached_input_per_1m") is not None
            else None
        ),
    }


def _latency_prompt() -> str:
    filler = "Preflight checks that this endpoint answers inside the testable band. "
    text = (filler * ((LATENCY_PROMPT_CHARS // len(filler)) + 1))[:LATENCY_PROMPT_CHARS]
    return text + "\nReply with a numbered list from 1 to 20."


def _delta_text(delta: dict[str, Any]) -> tuple[str, str]:
    """Split one delta/message into ``(content, reasoning)`` text.

    Extended-thinking models spend the bounded completion budget in
    ``reasoning_content`` (``reasoning`` on some providers) and emit little or
    no ``content`` until they stop thinking. Counting only ``content`` would
    report a working model as generating nothing.
    """
    raw_content = delta.get("content")
    content = raw_content if isinstance(raw_content, str) else ""
    reasoning = "".join(
        piece
        for piece in (delta.get("reasoning_content"), delta.get("reasoning"))
        if isinstance(piece, str)
    )
    return content, reasoning


def _stream_content_and_usage(text: str) -> tuple[str, str, dict[str, Any]]:
    """Parse an OpenAI-style SSE stream (or a plain JSON body).

    Returns ``(content, reasoning, usage)``.
    """
    content: list[str] = []
    reasoning: list[str] = []
    usage: dict[str, Any] = {}
    saw_event = False
    for line in text.splitlines():
        if not line.startswith("data:"):
            continue
        data = line[len("data:") :].strip()
        if not data or data == "[DONE]":
            continue
        saw_event = True
        try:
            payload = json.loads(data)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(payload, dict):
            continue
        if isinstance(payload.get("usage"), dict):
            usage = payload["usage"]
        for choice in payload.get("choices") or []:
            if not isinstance(choice, dict):
                continue
            delta = choice.get("delta") or {}
            if isinstance(delta, dict):
                piece, thinking = _delta_text(delta)
                content.append(piece)
                reasoning.append(thinking)
    if not saw_event:
        try:
            payload = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            payload = {}
        if isinstance(payload, dict):
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            for choice in payload.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                message = choice.get("message") or {}
                if isinstance(message, dict):
                    piece, thinking = _delta_text(message)
                    content.append(piece)
                    reasoning.append(thinking)
    return "".join(content), "".join(reasoning), usage


def _usage_completion_tokens(usage: dict[str, Any]) -> int:
    try:
        return max(0, int(usage.get("completion_tokens") or 0))
    except (TypeError, ValueError):
        return 0


def _completion_tokens(usage: dict[str, Any], content: str, reasoning: str = "") -> int:
    tokens = _usage_completion_tokens(usage)
    if tokens > 0:
        return tokens
    generated = content + reasoning
    if generated:
        return max(1, len(generated) // 4)
    return 0


def _bounded_payload(model_id: str) -> dict[str, Any]:
    # Ask for usage the same way the gateway does (benchy/gateway.py): a
    # streamed response only carries token accounting when the request opts in.
    return {
        "model": model_id,
        "messages": [{"role": "user", "content": _latency_prompt()}],
        "max_tokens": LATENCY_MAX_TOKENS,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0,
    }


class ModelPreflight:
    """Probe one model: catalog, chat, bounded latency, pricing metadata."""

    def __init__(
        self,
        settings: Settings,
        store: Optional[Store] = None,
        *,
        transport: Optional[Transport] = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        latency_timeout_s: float = LATENCY_TIMEOUT_S,
        min_tokens_per_second: float = MIN_TOKENS_PER_SECOND,
        max_ttft_ms: float = MAX_TTFT_MS,
    ):
        self.settings = settings
        self.store = store
        self.transport = transport or UrllibTransport()
        self.timeout_s = float(timeout_s)
        self.latency_timeout_s = float(latency_timeout_s)
        self.min_tokens_per_second = float(min_tokens_per_second)
        self.max_ttft_ms = float(max_ttft_ms)

    # -- public -----------------------------------------------------------

    def probe(
        self,
        model: ModelRef | str,
        *,
        project_id: Optional[str] = None,
        task_count: int = 0,
        full_run: Optional[bool] = None,
        persist: bool = True,
    ) -> PreflightResult:
        if isinstance(model, str):
            if self.store is None:
                raise ValueError("a model ref requires a store to resolve it")
            model = self.store.resolve_model(model, project_id)
        task_count = max(0, int(task_count or 0))
        if full_run is None:
            full_run = task_count >= FULL_RUN_TASK_COUNT
        endpoint = self._endpoint_for(model)
        model_info = self._model_info_for(endpoint, model.model_id)
        pricing = self._merged_pricing(endpoint, model_info)

        if model.provider == "benchy-fake" or model.base_url.startswith("fake://"):
            result = self._fixture_result(
                model, pricing, task_count=task_count, full_run=full_run
            )
        else:
            result = self._live_result(
                model, pricing, task_count=task_count, full_run=full_run
            )
        if persist:
            self._persist(endpoint, model_info, result)
        return result

    def probe_connection(
        self,
        model: ModelRef,
        *,
        api_key_override: Optional[str] = None,
        task_count: int = 0,
    ) -> PreflightResult:
        """Quick "test connection" probe: catalog + minimal chat only.

        This is deliberately not the run preflight: it does not measure
        latency, does not persist metadata, and works for a transient endpoint
        that has not been saved yet.  ``api_key_override`` lets the guided setup
        test a pasted key in memory without writing it anywhere.  The returned
        result uses the same failure classes as :meth:`probe`.
        """
        task_count = max(0, int(task_count or 0))
        full_run = task_count >= FULL_RUN_TASK_COUNT
        endpoint = self._endpoint_for(model)
        model_info = self._model_info_for(endpoint, model.model_id)
        pricing = self._merged_pricing(endpoint, model_info)
        if model.provider == "benchy-fake" or model.base_url.startswith("fake://"):
            return self._fixture_result(
                model, pricing, task_count=task_count, full_run=full_run
            )
        return self._live_result(
            model,
            pricing,
            task_count=task_count,
            full_run=full_run,
            measure_latency=False,
            api_key_override=api_key_override,
        )

    # -- resolution -------------------------------------------------------

    def _endpoint_for(self, model: ModelRef) -> Optional[ModelEndpoint]:
        if self.store is None or not model.endpoint_id:
            return None
        try:
            return self.store.get_endpoint(model.endpoint_id)
        except NotFound:
            return None

    @staticmethod
    def _model_info_for(
        endpoint: Optional[ModelEndpoint], model_id: str
    ) -> Optional[ModelInfo]:
        if endpoint is None:
            return None
        for item in endpoint.models:
            if item.model_id == model_id:
                return item
        return None

    @staticmethod
    def _merged_pricing(
        endpoint: Optional[ModelEndpoint], model_info: Optional[ModelInfo]
    ) -> dict[str, Any]:
        pricing = dict(endpoint.pricing or {}) if endpoint is not None else {}
        if model_info is not None:
            pricing.update(model_info.pricing or {})
        return pricing

    # -- fixture ----------------------------------------------------------

    def _fixture_result(
        self,
        model: ModelRef,
        pricing: dict[str, Any],
        *,
        task_count: int,
        full_run: bool,
    ) -> PreflightResult:
        meta = pricing_metadata(pricing)
        checks = [
            PreflightCheck(
                "catalog",
                "pass",
                "fixture provider: model is registered in the local catalog",
                metadata={"listed": True, "fixture": True},
            ),
            PreflightCheck(
                "chat",
                "pass",
                "fixture provider: deterministic fake model answers chat completions",
                metadata={"fixture": True},
            ),
            PreflightCheck(
                "latency",
                "skipped",
                "fixture provider: live TTFT/TPS is not measured for the deterministic fake",
                metadata={"measured": False, "fixture": True},
            ),
        ]
        return PreflightResult(
            model=self._model_public(model),
            verdict="pass",
            reason=(
                f"fixture model {model.model_id} is available; live latency is not "
                "measured for the deterministic fixture provider"
            ),
            checks=checks,
            entitlement={
                "catalog_ok": True,
                "listed": True,
                "chat_ok": True,
                "fixture": True,
            },
            latency={"measured": False, "fixture": True},
            pricing=meta,
            task_count=task_count,
            full_run=full_run,
        )

    # -- live -------------------------------------------------------------

    def _live_result(
        self,
        model: ModelRef,
        pricing: dict[str, Any],
        *,
        task_count: int,
        full_run: bool,
        measure_latency: bool = True,
        api_key_override: Optional[str] = None,
    ) -> PreflightResult:
        checks: list[PreflightCheck] = []
        failures: list[tuple[str, str]] = []
        api_key = (
            api_key_override
            if api_key_override is not None
            else self.settings.api_key_for(model.api_key_ref)
        )

        base = (model.base_url or "").rstrip("/")
        if not base.startswith(("http://", "https://")):
            detail = (
                f"endpoint {model.endpoint_id} has base_url {model.base_url!r}; "
                "expected an http(s) OpenAI-compatible base URL"
            )
            checks.append(
                PreflightCheck(
                    "catalog", "fail", detail, metadata={"config_error": True}
                )
            )
            return self._finish(
                model,
                pricing,
                checks,
                failures=[("config_error", detail)],
                entitlement={"catalog_ok": False, "listed": False, "chat_ok": False},
                latency={"measured": False},
                task_count=task_count,
                full_run=full_run,
            )

        headers = {"Accept": "application/json", "Content-Type": "application/json"}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        catalog_headers = {"Accept": "application/json"}
        if api_key:
            catalog_headers["Authorization"] = f"Bearer {api_key}"

        # --- (a) provider catalog ---------------------------------------
        listed = False
        catalog_ok = False
        catalog_response = self._request(
            "GET", base + "/models", headers=catalog_headers, timeout=self.timeout_s
        )
        if catalog_response.error:
            failure = catalog_response.failure_class
            detail = (
                f"provider /models did not answer ({failure}): {catalog_response.detail}"
            )
            checks.append(
                PreflightCheck("catalog", "fail", detail, metadata={"failure": failure})
            )
            failures.append((failure, detail))
        elif catalog_response.response is not None:
            response = catalog_response.response
            if response.status == 200:
                payload = response.json()
                models = [
                    str(item.get("id"))
                    for item in payload.get("data") or []
                    if isinstance(item, dict) and item.get("id")
                ]
                catalog_ok = True
                listed = model.model_id in models
                if listed:
                    checks.append(
                        PreflightCheck(
                            "catalog",
                            "pass",
                            f"provider /models lists {model.model_id} "
                            f"({len(models)} model(s) offered)",
                            http_status=200,
                            metadata={"listed": True, "model_count": len(models)},
                        )
                    )
                else:
                    detail = (
                        f"provider /models does not list {model.model_id}; "
                        f"the endpoint is reachable but this model is not entitled "
                        f"({len(models)} other model(s) offered)"
                    )
                    checks.append(
                        PreflightCheck(
                            "catalog",
                            "fail",
                            detail,
                            http_status=200,
                            metadata={"listed": False, "model_count": len(models)},
                        )
                    )
                    failures.append(("model_not_listed", detail))
            elif response.status in {401, 403}:
                failure = classify_http_status(response.status)
                detail = (
                    f"provider /models refused entitlement for {model.model_id}: "
                    f"HTTP {response.status} ({failure})"
                )
                checks.append(
                    PreflightCheck(
                        "catalog",
                        "fail",
                        detail,
                        http_status=response.status,
                        metadata={"failure": failure},
                    )
                )
                failures.append((failure, detail))
                # The same credential would fail the chat call too. Record the
                # entitlement refusal and stop instead of spending another call.
                return self._finish(
                    model,
                    pricing,
                    checks,
                    failures=failures,
                    entitlement={
                        "catalog_ok": False,
                        "listed": False,
                        "chat_ok": False,
                    },
                    latency={"measured": False},
                    task_count=task_count,
                    full_run=full_run,
                )
            elif response.status == 404:
                checks.append(
                    PreflightCheck(
                        "catalog",
                        "warn",
                        "provider has no /models catalog (HTTP 404); "
                        "continuing with the chat probe",
                        http_status=404,
                        metadata={"catalog_available": False},
                    )
                )
            else:
                failure = classify_http_status(response.status)
                detail = (
                    f"provider /models returned HTTP {response.status} ({failure})"
                )
                checks.append(
                    PreflightCheck(
                        "catalog",
                        "warn" if response.status == 429 else "fail",
                        detail,
                        http_status=response.status,
                        metadata={"failure": failure},
                    )
                )
                if response.status != 429:
                    failures.append((failure, detail))

        entitlement: dict[str, Any] = {
            "catalog_ok": catalog_ok,
            "listed": listed,
            "chat_ok": False,
        }

        # --- (b) minimal chat completion --------------------------------
        chat_payload = {
            "model": model.model_id,
            "messages": [
                {"role": "user", "content": "Reply with exactly: OK"}
            ],
            "max_tokens": MIN_COMPLETION_TOKENS,
            "temperature": 0,
        }
        chat_response = self._request(
            "POST",
            base + "/chat/completions",
            headers=headers,
            body=json.dumps(chat_payload).encode("utf-8"),
            timeout=self.timeout_s,
        )
        chat_ok = False
        if chat_response.error:
            failure = chat_response.failure_class
            detail = f"chat completion did not answer ({failure}): {chat_response.detail}"
            checks.append(
                PreflightCheck("chat", "fail", detail, metadata={"failure": failure})
            )
            failures.append((failure, detail))
        elif chat_response.response is not None:
            response = chat_response.response
            if 200 <= response.status < 300:
                payload = response.json()
                choices = payload.get("choices") or []
                if choices:
                    chat_ok = True
                    message = (
                        choices[0].get("message") if isinstance(choices[0], dict) else {}
                    ) or {}
                    content = str(message.get("content") or "")
                    finish = (choices[0] or {}).get("finish_reason") if isinstance(choices[0], dict) else ""
                    checks.append(
                        PreflightCheck(
                            "chat",
                            "pass",
                            f"chat completion answered (finish_reason={finish or 'unknown'}, "
                            f"{len(content)} content char(s))",
                            http_status=response.status,
                            metadata={"content_chars": len(content)},
                        )
                    )
                else:
                    detail = (
                        f"chat completion returned HTTP {response.status} without choices; "
                        "the model did not produce a usable answer"
                    )
                    checks.append(
                        PreflightCheck(
                            "chat",
                            "fail",
                            detail,
                            http_status=response.status,
                            metadata={"failure": "invalid_response"},
                        )
                    )
                    failures.append(("invalid_response", detail))
            else:
                failure = classify_http_status(response.status)
                detail = (
                    f"chat completion failed: HTTP {response.status} ({failure})"
                )
                checks.append(
                    PreflightCheck(
                        "chat",
                        "fail",
                        detail,
                        http_status=response.status,
                        metadata={"failure": failure},
                    )
                )
                failures.append((failure, detail))
        entitlement["chat_ok"] = chat_ok

        # --- (c) bounded latency probe ----------------------------------
        latency: dict[str, Any] = {
            "measured": False,
            "min_tokens_per_second": self.min_tokens_per_second,
            "max_ttft_ms": self.max_ttft_ms,
        }
        if not measure_latency:
            latency["reason"] = "connection_test"
            checks.append(
                PreflightCheck(
                    "latency",
                    "skipped",
                    "connection test: latency is measured by the model preflight, not this check",
                    metadata={"connection_test": True},
                )
            )
        elif not chat_ok:
            checks.append(
                PreflightCheck(
                    "latency",
                    "skipped",
                    "latency is not measured because the model did not answer a chat completion",
                )
            )
        else:
            latency, latency_check = self._latency_probe(
                model, base, headers
            )
            checks.append(latency_check)
            if latency_check.status == "fail":
                failures.append(
                    (str(latency_check.metadata.get("failure") or "invalid_response"),
                     latency_check.detail)
                )

        return self._finish(
            model,
            pricing,
            checks,
            failures=failures,
            entitlement=entitlement,
            latency=latency,
            task_count=task_count,
            full_run=full_run,
        )

    def _latency_probe(
        self, model: ModelRef, base_url: str, headers: dict[str, str]
    ) -> tuple[dict[str, Any], PreflightCheck]:
        payload = _bounded_payload(model.model_id)
        bounded = {
            "max_tokens": LATENCY_MAX_TOKENS,
            "prompt_chars": len(payload["messages"][0]["content"]),
            "timeout_s": self.latency_timeout_s,
            "stream_options": True,
        }
        probe = self._request(
            "POST",
            base_url + "/chat/completions",
            headers=headers,
            body=json.dumps(payload).encode("utf-8"),
            timeout=self.latency_timeout_s,
            stream=True,
        )
        streamed = True
        response = probe.response
        # An upstream that predates ``stream_options`` rejects it with a 400
        # naming the field. Retry exactly once as a stream without it (the same
        # discipline as the gateway): accounting then falls back to the deltas
        # we can see, instead of turning a measurement into a 400.
        if (
            response is not None
            and response.status == 400
            and payload.get("stream_options")
            and b"stream_options" in response.body
        ):
            payload = {k: v for k, v in payload.items() if k != "stream_options"}
            bounded["stream_options"] = False
            probe = self._request(
                "POST",
                base_url + "/chat/completions",
                headers=headers,
                body=json.dumps(payload).encode("utf-8"),
                timeout=self.latency_timeout_s,
                stream=True,
            )
            response = probe.response
        # A provider may reject streaming even though it answers chat. Retry
        # once without stream; TTFT is then an upper bound and disclosed.
        if (
            response is not None
            and response.status in {400, 404, 405, 422, 501}
        ):
            payload = dict(payload)
            payload["stream"] = False
            # ``stream_options`` is only meaningful for a streamed request.
            payload.pop("stream_options", None)
            probe = self._request(
                "POST",
                base_url + "/chat/completions",
                headers=headers,
                body=json.dumps(payload).encode("utf-8"),
                timeout=self.latency_timeout_s,
                stream=False,
            )
            streamed = False
            response = probe.response

        if probe.error or response is None:
            failure = probe.failure_class or "invalid_response"
            detail = f"latency probe did not answer ({failure}): {probe.detail}"
            return (
                {"measured": False, "bounded": bounded, "failure": failure},
                PreflightCheck(
                    "latency",
                    "fail",
                    detail,
                    metadata={"failure": failure, "bounded": bounded},
                ),
            )
        if not 200 <= response.status < 300:
            failure = classify_http_status(response.status)
            detail = (
                f"latency probe failed: HTTP {response.status} ({failure})"
            )
            return (
                {"measured": False, "bounded": bounded, "failure": failure},
                PreflightCheck(
                    "latency",
                    "fail",
                    detail,
                    http_status=response.status,
                    metadata={"failure": failure, "bounded": bounded},
                ),
            )

        content, reasoning, usage = _stream_content_and_usage(response.text)
        tokens = _completion_tokens(usage, content, reasoning)
        token_source = "usage" if _usage_completion_tokens(usage) > 0 else "estimate"
        elapsed_s = float(
            response.elapsed_s
            if response.elapsed_s is not None
            else (response.first_byte_s or 0.0)
        )
        ttft_s = response.first_byte_s
        estimated = False
        if ttft_s is None:
            ttft_s = elapsed_s
            estimated = True
        if not streamed:
            # Without a stream only the whole-response duration is observable.
            ttft_s = elapsed_s
            estimated = True
        ttft_s = min(max(0.0, float(ttft_s)), elapsed_s)
        ttft_ms = ttft_s * 1000.0
        if tokens <= 0:
            # A 200 with nothing to count is not a slow model: the probe failed
            # to observe generation (no usage chunk, no content, no reasoning).
            # Say so; never report "0.00 tok/s < band" for a model that answered.
            latency = {
                "measured": False,
                "unmeasurable": True,
                "reason": (
                    "unmeasurable: the 200 response carried no usage chunk and "
                    "no content or reasoning tokens to count"
                ),
                "streamed": streamed,
                "ttft_ms": round(ttft_ms, 1),
                "elapsed_ms": round(elapsed_s * 1000.0, 1),
                "ttft_estimated": estimated,
                "bounded": bounded,
            }
            return latency, PreflightCheck(
                "latency",
                "skipped",
                "latency throughput is "
                + latency["reason"]
                + "; the testable band was not applied and the model is not "
                "called slow",
                latency_ms=round(ttft_ms, 1),
                metadata={
                    "bounded": bounded,
                    "unmeasurable": True,
                    "ttft_estimated": estimated,
                },
            )
        if not streamed or estimated:
            # Buffered responses cannot separate wait time from generation time;
            # report whole-request throughput rather than a fantasy TTFT split.
            tps = tokens / elapsed_s if tokens > 0 and elapsed_s > 0 else 0.0
        else:
            generation_s = max(elapsed_s - ttft_s, 0.001)
            tps = tokens / generation_s if tokens > 0 else 0.0
        band_ok = ttft_ms <= self.max_ttft_ms and tps >= self.min_tokens_per_second
        latency = {
            "measured": True,
            "streamed": streamed,
            "ttft_ms": round(ttft_ms, 1),
            "tokens_per_second": round(tps, 3),
            "completion_tokens": tokens,
            "token_source": token_source,
            "elapsed_ms": round(elapsed_s * 1000.0, 1),
            "ttft_estimated": estimated,
            "bounded": bounded,
            "band": {
                "ok": band_ok,
                "min_tokens_per_second": self.min_tokens_per_second,
                "max_ttft_ms": self.max_ttft_ms,
            },
        }
        if band_ok:
            detail = (
                f"bounded request answered: TTFT {ttft_ms:.0f} ms, "
                f"{tps:.2f} tok/s over {tokens} token(s)"
            )
            if estimated:
                detail += " (TTFT is an upper bound: response was buffered)"
            return latency, PreflightCheck(
                "latency",
                "pass",
                detail,
                latency_ms=round(ttft_ms, 1),
                metadata={"bounded": bounded, "ttft_estimated": estimated},
            )
        reasons: list[str] = []
        if ttft_ms > self.max_ttft_ms:
            reasons.append(f"TTFT {ttft_ms:.0f} ms > {self.max_ttft_ms:.0f} ms")
        if tps < self.min_tokens_per_second:
            reasons.append(
                f"{tps:.2f} tok/s < {self.min_tokens_per_second:.2f} tok/s"
            )
        detail = (
            "model is below the testable band: " + ", ".join(reasons)
        )
        return latency, PreflightCheck(
            "latency",
            "warn",
            detail,
            latency_ms=round(ttft_ms, 1),
            metadata={"bounded": bounded, "below_band": True},
        )

    # -- result assembly --------------------------------------------------

    def _finish(
        self,
        model: ModelRef,
        pricing: dict[str, Any],
        checks: list[PreflightCheck],
        *,
        failures: list[tuple[str, str]],
        entitlement: dict[str, Any],
        latency: dict[str, Any],
        task_count: int,
        full_run: bool,
    ) -> PreflightResult:
        meta = pricing_metadata(pricing)
        warnings: list[str] = []
        below_band = False
        for check in checks:
            if check.status == "warn" and check.detail not in warnings:
                warnings.append(check.detail)
            if check.name == "latency" and check.metadata.get("below_band"):
                below_band = True
        failure_class = ""
        if failures:
            failure_class = max(
                (item[0] for item in failures),
                key=lambda item: _FAILURE_PRIORITY.get(item, 0),
            )
        if failure_class:
            verdict = "fail"
            reason = next(
                (detail for cls, detail in failures if cls == failure_class),
                failures[0][1],
            )
        elif warnings:
            verdict = "warn"
            reason = warnings[0]
        else:
            verdict = "pass"
            latency_bits = []
            if latency.get("measured"):
                latency_bits.append(f"TTFT {latency.get('ttft_ms')} ms")
                latency_bits.append(f"{latency.get('tokens_per_second')} tok/s")
            reason = (
                f"model {model.model_id} is entitled and answered"
                + (f" ({', '.join(latency_bits)})" if latency_bits else "")
            )
        return PreflightResult(
            model=self._model_public(model),
            verdict=verdict,
            reason=reason,
            failure_class=failure_class,
            checks=checks,
            entitlement=entitlement,
            latency=latency,
            pricing=meta,
            task_count=task_count,
            full_run=full_run,
            warnings=warnings,
            below_band=below_band,
        )

    @staticmethod
    def _model_public(model: ModelRef) -> dict[str, Any]:
        return {
            "endpoint_id": model.endpoint_id,
            "model_id": model.model_id,
            "label": model.label or model.model_id,
            "provider": model.provider,
            "base_url": model.base_url,
            "ref": f"{model.endpoint_id}::{model.model_id}",
        }

    # -- transport --------------------------------------------------------

    def _request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[dict[str, str]] = None,
        body: Optional[bytes] = None,
        timeout: float,
        stream: bool = False,
    ) -> "_RequestOutcome":
        try:
            response = self.transport.request(
                method,
                url,
                headers=headers,
                body=body,
                timeout=timeout,
                stream=stream,
            )
        except urllib.error.HTTPError as exc:
            # A transport may surface an HTTP error instead of a response;
            # normalise it so 401/403/404 classify the same way everywhere.
            try:
                payload = exc.read()
            except Exception:  # noqa: BLE001 - keep the status even without a body
                payload = b""
            return _RequestOutcome(
                response=TransportResponse(
                    status=exc.code,
                    body=payload,
                    headers={k: v for k, v in exc.headers.items()} if exc.headers else {},
                )
            )
        except Exception as exc:  # noqa: BLE001 - a probe must record, not raise
            return _RequestOutcome(
                response=None,
                failure_class=classify_exception(exc),
                detail=f"{type(exc).__name__}: {exc}"[:500],
            )
        return _RequestOutcome(response=response)

    # -- persistence ------------------------------------------------------

    def _persist(
        self,
        endpoint: Optional[ModelEndpoint],
        model_info: Optional[ModelInfo],
        result: PreflightResult,
    ) -> None:
        if self.store is None or endpoint is None:
            return
        try:
            rate_limits = dict(endpoint.rate_limits or {})
            rate_limits["preflight"] = {
                "verdict": result.verdict,
                "failure_class": result.failure_class,
                "reason": result.reason,
                "task_count": result.task_count,
                "full_run": result.full_run,
                "probed_at": result.probed_at,
                "entitlement": dict(result.entitlement),
                "latency": dict(result.latency),
                "pricing": dict(result.pricing),
            }
            endpoint.rate_limits = rate_limits
            if model_info is not None and result.pricing.get("free_tier") is not None:
                pricing = dict(model_info.pricing or {})
                pricing["free_tier"] = result.pricing["free_tier"]
                source = str(result.pricing.get("free_tier_source") or "")
                if source:
                    pricing.setdefault("free_tier_source", source)
                model_info.pricing = pricing
                endpoint.models = [
                    model_info if item.model_id == model_info.model_id else item
                    for item in endpoint.models
                ]
            self.store.save_endpoint(endpoint)
        except Exception:  # noqa: BLE001 - metadata persistence is best-effort
            return


@dataclass
class _RequestOutcome:
    response: Optional[TransportResponse]
    failure_class: str = ""
    detail: str = ""

    @property
    def error(self) -> bool:
        return self.response is None
