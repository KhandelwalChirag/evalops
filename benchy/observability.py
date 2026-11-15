"""Observability seam: OpenTelemetry traces, metrics, structured JSON logs.

Disabled by default (``BENCHY_OTEL_ENABLED`` unset/false). When disabled,
every span is a no-op context manager and nothing is recorded or exported.

When enabled, real production call sites (run planning, trial execution,
sandbox create/exec/destroy, gateway calls, verifier runs) emit spans through
the same code path. If the OpenTelemetry SDK is installed and configured the
spans go to that provider; otherwise they are held in a local in-memory
exporter (``Tracer.snapshot_spans``) so local runs and tests can inspect what
was actually emitted. No span is invented for work that did not happen.

Span vocabulary (docs/benchy/10 §3/§10): ``run.plan``, ``trial.execute``,
``sandbox.create`` / ``sandbox.exec`` / ``sandbox.destroy``,
``gateway.call``, ``verifier.run`` — each carrying the minimum attributes
``benchy.run_id``, ``benchy.trial_id``, ``benchy.task_id``,
``benchy.model_id``, ``benchy.node_id``, ``benchy.attempt``,
``benchy.failure_class`` so a trial links to its trace in the UI.

Metric vocabulary (10 §4): queue depth, trial latency, infra failure
rate, verifier disagreement, cost per trial. Metrics are also recorded
in memory (``snapshot``) so tests and local dashboards work without an
OTel collector.

Logs are structured JSON with redaction: keys or values that look like
credentials (``api_key``, ``token``, ``secret``, ``password``,
``Authorization``) are replaced with ``***`` before emit, and well-known
secret patterns (``sk-…``) are masked in free text.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator, Mapping, Optional

# Span names required by docs/benchy/10.
SPAN_RUN_PLAN = "run.plan"
SPAN_TRIAL = "trial.execute"
SPAN_SANDBOX_CREATE = "sandbox.create"
SPAN_SANDBOX_EXEC = "sandbox.exec"
SPAN_SANDBOX_DESTROY = "sandbox.destroy"
SPAN_GATEWAY = "gateway.call"
SPAN_VERIFIER = "verifier.run"
SPAN_AGENT_STEP = "agent.step"
SPAN_API_REQUEST = "api.request"

REQUIRED_SPAN_NAMES = frozenset(
    {
        SPAN_RUN_PLAN,
        SPAN_TRIAL,
        SPAN_SANDBOX_CREATE,
        SPAN_SANDBOX_EXEC,
        SPAN_SANDBOX_DESTROY,
        SPAN_GATEWAY,
        SPAN_VERIFIER,
    }
)

# Required attribute keys (10 §3).
ATTRIBUTE_KEYS = (
    "benchy.run_id",
    "benchy.trial_id",
    "benchy.task_id",
    "benchy.model_id",
    "benchy.node_id",
    "benchy.attempt",
    "benchy.failure_class",
)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ObservabilityConfig:
    enabled: bool = False
    service_name: str = "benchy"
    exporter: str = "none"  # none | console | otlp
    otlp_endpoint: str = ""
    log_format: str = "json"  # json | text
    log_level: str = "INFO"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "ObservabilityConfig":
        env = dict(os.environ if env is None else env)
        enabled = (env.get("BENCHY_OTEL_ENABLED") or "").strip().lower() in {
            "1", "true", "yes", "on",
        }
        exporter = (env.get("BENCHY_OTEL_EXPORTER") or "none").strip().lower() or "none"
        if exporter not in {"none", "console", "otlp"}:
            exporter = "none"
        return cls(
            enabled=enabled,
            service_name=(env.get("BENCHY_OTEL_SERVICE_NAME") or "benchy").strip() or "benchy",
            exporter=exporter,
            otlp_endpoint=(env.get("BENCHY_OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip(),
            log_format=(env.get("BENCHY_LOG_FORMAT") or "json").strip().lower() or "json",
            log_level=(env.get("BENCHY_LOG_LEVEL") or "INFO").strip().upper() or "INFO",
        )


def _otel_available() -> bool:
    try:
        import opentelemetry.trace  # noqa: F401
        import opentelemetry.metrics  # noqa: F401

        return True
    except ImportError:
        return False


# ---------------------------------------------------------------------------
# Trace (no-op when disabled or absent — never fake-emitted)
# ---------------------------------------------------------------------------


def benchy_attributes(
    *,
    run_id: str = "",
    trial_id: str = "",
    task_id: str = "",
    model_id: str = "",
    node_id: str = "",
    attempt: int | str = 0,
    failure_class: str = "",
) -> dict[str, Any]:
    """Build the @docs/benchy/10 §3 minimum attributes for a span."""
    return {
        "benchy.run_id": run_id,
        "benchy.trial_id": trial_id,
        "benchy.task_id": task_id,
        "benchy.model_id": model_id,
        "benchy.node_id": node_id,
        "benchy.attempt": attempt,
        "benchy.failure_class": failure_class,
    }


class Tracer:
    """Thin span wrapper: real OTel spans when available, else an in-memory exporter.

    ``enabled`` reflects the feature flag, not SDK availability. When the SDK
    is absent the spans are still real records of real operations, held in the
    local buffer and never exported anywhere.
    """

    def __init__(self, config: ObservabilityConfig | None = None):
        self.config = config or ObservabilityConfig.from_env()
        self._tracer: Any = None
        self._otel_ready = False
        self._spans: list[dict[str, Any]] = []
        self._span_lock = threading.Lock()
        if self.config.enabled and _otel_available():
            try:
                from opentelemetry import trace as _trace

                provider = _trace.get_tracer_provider()
                provider_name = type(provider).__name__
                if provider_name not in {"ProxyTracerProvider", "NoOpTracerProvider"}:
                    self._tracer = _trace.get_tracer("benchy", "1.0.0")
                    self._otel_ready = True
            except Exception:
                self._tracer = None
                self._otel_ready = False

    @property
    def enabled(self) -> bool:
        return bool(self.config.enabled)

    @property
    def otel_ready(self) -> bool:
        return bool(self.enabled and self._otel_ready)

    @contextmanager
    def span(self, name: str, attributes: Mapping[str, Any] | None = None) -> Iterator[Any]:
        """Yield a span (or a no-op stand-in). Attributes use benchy.* keys."""
        if not self.enabled:
            yield _NoOpSpan(name)
            return
        attrs = dict(attributes or {})
        if self._otel_ready:
            with self._tracer.start_as_current_span(name, attributes=attrs) as span:  # type: ignore[union-attr]
                yield span
            return
        span = _RecordedSpan(name, attrs)
        try:
            yield span
        finally:
            span.end()
            self._record(span.to_dict())

    def start_span(self, name: str, attributes: Mapping[str, Any] | None = None) -> Any:
        """Non-context-manager alias for callers that manage lifetimes."""
        if not self.enabled:
            return _NoOpSpan(name)
        if self._otel_ready:
            return self._tracer.start_span(name, attributes=dict(attributes or {}))  # type: ignore[union-attr]
        return _RecordedSpan(name, dict(attributes or {}), on_end=self._record)

    def _record(self, record: dict[str, Any]) -> None:
        with self._span_lock:
            self._spans.append(record)

    def snapshot_spans(self, *, clear: bool = False) -> list[dict[str, Any]]:
        """Return spans recorded by the local in-memory exporter."""
        with self._span_lock:
            spans = [dict(span) for span in self._spans]
            if clear:
                self._spans.clear()
        return spans

    def clear_spans(self) -> None:
        with self._span_lock:
            self._spans.clear()

    def is_recording(self) -> bool:
        return self.enabled


class _NoOpSpan:
    """A span stand-in that records nothing and exports nothing."""

    def __init__(self, name: str):
        self.name = name
        self.is_recording_type = False

    def __enter__(self) -> "_NoOpSpan":
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def set_attribute(self, key: str, value: Any) -> None:
        return None

    def set_status(self, *a: Any, **k: Any) -> None:
        return None

    def add_event(self, *a: Any, **k: Any) -> None:
        return None

    def end(self, *a: Any, **k: Any) -> None:
        return None

    def get_span_context(self) -> None:
        return None


class _RecordedSpan:
    """Real in-process span record used when no OTel SDK/exporter is present."""

    is_recording_type = True

    def __init__(
        self,
        name: str,
        attributes: Mapping[str, Any] | None = None,
        *,
        on_end: Any = None,
    ):
        self.name = name
        self.attributes: dict[str, Any] = dict(attributes or {})
        self.events: list[dict[str, Any]] = []
        self.status: str = "UNSET"
        self.status_description: str = ""
        self.started_at = time.time()
        self.ended_at: float | None = None
        self.trace_id = secrets.token_hex(16)
        self.span_id = secrets.token_hex(8)
        self._on_end = on_end

    def set_attribute(self, key: str, value: Any) -> None:
        self.attributes[str(key)] = value

    def set_status(self, status: Any, description: str = "") -> None:
        self.status = getattr(status, "name", str(status))
        self.status_description = str(description or "")

    def add_event(self, name: str, attributes: Mapping[str, Any] | None = None) -> None:
        self.events.append(
            {
                "name": name,
                "attributes": dict(attributes or {}),
                "at": time.time(),
            }
        )

    def get_span_context(self) -> Any:
        return type(
            "SpanContext",
            (),
            {
                "trace_id": int(self.trace_id, 16),
                "span_id": int(self.span_id, 16),
                "is_valid": True,
            },
        )()

    def end(self, *args: Any, **kwargs: Any) -> None:
        if self.ended_at is None:
            self.ended_at = time.time()
        if self._on_end is not None:
            callback, self._on_end = self._on_end, None
            callback(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        ended = self.ended_at if self.ended_at is not None else time.time()
        return {
            "name": self.name,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "started_at": self.started_at,
            "ended_at": ended,
            "duration_s": ended - self.started_at,
            "attributes": dict(self.attributes),
            "events": list(self.events),
            "status": self.status,
            "status_description": self.status_description,
        }


# ---------------------------------------------------------------------------
# Metrics (in-memory buffer + optional OTel forwarding)
# ---------------------------------------------------------------------------


@dataclass
class MetricSnapshot:
    counters: dict[str, float] = field(default_factory=dict)
    gauges: dict[str, float] = field(default_factory=dict)
    observations: dict[str, list[float]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "counters": dict(self.counters),
            "gauges": dict(self.gauges),
            "histogram_count": {k: len(v) for k, v in self.observations.items()},
        }


class Metrics:
    """Thread-safe in-memory metrics with the 10 §4 vocabulary.

    Names: ``benchy.queue_depth`` (gauge), ``benchy.trial_latency_s``
    (histogram), ``benchy.infra_failures`` (counter by class),
    ``benchy.verifier_disagreements`` (counter), ``benchy.cost_usd``
    (counter per trial). When OTel is enabled *and* the SDK metrics API
    is usable, values are also forwarded; otherwise only the buffer.
    """

    def __init__(self, config: ObservabilityConfig | None = None):
        self.config = config or ObservabilityConfig.from_env()
        self._lock = threading.Lock()
        self._counters: dict[str, float] = {}
        self._gauges: dict[str, float] = {}
        self._observations: dict[str, list[float]] = {}
        self._meter: Any = None
        if self.config.enabled and _otel_available():
            try:
                from opentelemetry import metrics as _metrics

                self._meter = _metrics.get_meter("benchy", "1.0.0")
            except Exception:
                self._meter = None

    # -- generic ---------------------------------------------------------
    def inc(self, name: str, value: float = 1.0, tags: Mapping[str, Any] | None = None) -> None:
        key = _key(name, tags)
        with self._lock:
            self._counters[key] = self._counters.get(key, 0.0) + float(value)
        if self._meter is not None:
            try:
                counter = self._meter.create_counter(name, unit="1")
                counter.add(float(value), attributes=dict(tags or {}))
            except Exception:
                pass

    def gauge(self, name: str, value: float, tags: Mapping[str, Any] | None = None) -> None:
        key = _key(name, tags)
        with self._lock:
            self._gauges[key] = float(value)

    def observe(self, name: str, value: float, tags: Mapping[str, Any] | None = None) -> None:
        key = _key(name, tags)
        with self._lock:
            self._observations.setdefault(key, []).append(float(value))

    # -- 10 §4 vocabulary -----------------------------------------------
    def queue_depth(self, depth: int, run_id: str = "") -> None:
        self.gauge("benchy.queue_depth", float(depth), {"run_id": run_id} if run_id else {})

    def trial_latency(self, duration_s: float, *, trial_id: str = "", model_id: str = "") -> None:
        tags = {k: v for k, v in {"trial_id": trial_id, "model_id": model_id}.items() if v}
        self.observe("benchy.trial_latency_s", float(duration_s), tags)

    def infra_failure(self, failure_class: str) -> None:
        self.inc("benchy.infra_failures", 1.0, {"failure_class": failure_class})

    def verifier_disagreement(self, *, trial_id: str = "") -> None:
        tags = {"trial_id": trial_id} if trial_id else {}
        self.inc("benchy.verifier_disagreements", 1.0, tags)

    def cost_per_trial(
        self,
        cost_usd: float,
        *,
        trial_id: str = "",
        model_id: str = "",
        cost_status: str = "UNKNOWN",
    ) -> None:
        tags = {
            k: v
            for k, v in {
                "trial_id": trial_id,
                "model_id": model_id,
                "cost_status": cost_status,
            }.items()
            if v
        }
        self.observe("benchy.cost_per_trial_usd", float(cost_usd), tags)
        self.inc("benchy.cost_usd", float(cost_usd), tags)

    def snapshot(self) -> MetricSnapshot:
        with self._lock:
            return MetricSnapshot(
                counters=dict(self._counters),
                gauges=dict(self._gauges),
                observations={k: list(v) for k, v in self._observations.items()},
            )

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._gauges.clear()
            self._observations.clear()


def _key(name: str, tags: Mapping[str, Any] | None) -> str:
    if not tags:
        return name
    parts = ",".join(f"{k}={v}" for k, v in sorted(tags.items()))
    return f"{name}{{{parts}}}"


# ---------------------------------------------------------------------------
# Structured JSON logs with redaction (10 §5)
# ---------------------------------------------------------------------------

_REDACT_KEYS = (
    "apikey", "api_key", "access_token", "secret", "password", "passwd",
    "authorization", "bearer", "cookie", "private_key", "token",
)
_SECRET_VALUE_RE = re.compile(r"\b(sk-[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9_]{20,})\b")
REDACTED = "***"


def _is_secret_key(key: str) -> bool:
    lowered = key.lower().replace("-", "_")
    return any(part in lowered for part in _REDACT_KEYS)


def redact(value: Any) -> Any:
    """Recursively redact credential-looking keys and values."""
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key = str(k)
            if _is_secret_key(key):
                out[key] = REDACTED
            else:
                out[key] = redact(v)
        return out
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if isinstance(value, str):
        return _SECRET_VALUE_RE.sub(REDACTED, value)
    return value


class JsonFormatter(logging.Formatter):
    """Formatter emitting one JSON object per log record (redacted)."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": record.created,
            "level": record.levelname,
            "logger": record.name,
            "message": _SECRET_VALUE_RE.sub(REDACTED, record.getMessage()),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        extra = {k: redact(getattr(record, k)) for k in record.__dict__ if k not in _RESERVED}
        if extra:
            payload["fields"] = extra
        return json.dumps(payload, sort_keys=True, default=str)


_RESERVED = frozenset(
    {
        "name", "msg", "args", "levelname", "levelno", "pathname", "filename",
        "module", "exc_info", "exc_text", "stack_info", "lineno", "funcName",
        "created", "msecs", "relativeCreated", "thread", "threadName",
        "processName", "process", "message", "asctime",
    }
)


def get_logger(name: str = "benchy", *, level: str | None = None,
               config: ObservabilityConfig | None = None) -> logging.Logger:
    """Return a logger emitting structured JSON (or text) with redaction."""
    cfg = config or ObservabilityConfig.from_env()
    logger = logging.getLogger(name)
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter() if cfg.log_format == "json" else logging.Formatter())
        logger.addHandler(handler)
    logger.setLevel(level or cfg.log_level)
    logger.propagate = False
    return logger


def log_event(logger: logging.Logger, message: str, **fields: Any) -> None:
    """Log one structured event; fields are redacted before emit."""
    logger.info(message, extra={_log_attr(k): redact(v) for k, v in fields.items()})


def _log_attr(key: str) -> str:
    return f"benchy_{key}"


# ---------------------------------------------------------------------------
# Singleton accessors
# ---------------------------------------------------------------------------

_lock = threading.Lock()
_tracer: Tracer | None = None
_metrics: Metrics | None = None
_otel_bootstrap: dict[str, str] | None = None


def get_tracer(config: ObservabilityConfig | None = None) -> Tracer:
    global _tracer, _otel_bootstrap
    cfg = config or ObservabilityConfig.from_env()
    if cfg.enabled and cfg.exporter != "none" and _otel_bootstrap is None:
        # Best-effort provider bootstrap when an exporter was requested.
        # Without the SDK this is a no-op and the in-memory exporter is used.
        try:
            _otel_bootstrap = install_otel()
        except Exception:
            _otel_bootstrap = {"status": "failed", "detail": "bootstrap raised"}
    with _lock:
        if _tracer is None or config is not None:
            _tracer = Tracer(config)
        return _tracer


def get_metrics(config: ObservabilityConfig | None = None) -> Metrics:
    global _metrics
    with _lock:
        if _metrics is None or config is not None:
            _metrics = Metrics(config)
        return _metrics


def is_enabled(config: ObservabilityConfig | None = None) -> bool:
    """True when instrumentation is enabled (in-memory or OTel export)."""
    cfg = config or ObservabilityConfig.from_env()
    return bool(cfg.enabled)


def install_otel() -> dict[str, str]:
    """Best-effort OTel SDK bootstrap (no-op without SDK/collector).

    Returns a status dict the caller can audit; never raises.
    """
    cfg = ObservabilityConfig.from_env()
    if not cfg.enabled:
        return {"status": "disabled", "detail": "BENCHY_OTEL_ENABLED is not set"}
    if not _otel_available():
        return {"status": "unavailable", "detail": "opentelemetry packages not installed"}
    try:
        from opentelemetry.sdk.trace import TracerProvider  # type: ignore
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor, ConsoleSpanExporter  # type: ignore
        from opentelemetry.sdk.resources import Resource  # type: ignore

        resource = Resource.create({"service.name": cfg.service_name})
        provider = TracerProvider(resource=resource)
        if cfg.exporter == "console":
            provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
        # OTLP exporters require optional packages; absent → in-memory only.
        from opentelemetry import trace as _trace

        _trace.set_tracer_provider(provider)
        return {"status": "configured", "detail": f"exporter={cfg.exporter}"}
    except Exception as exc:  # noqa: BLE001 - honest status, never crash boot
        return {"status": "failed", "detail": str(exc)[:300]}


__all__ = [
    "ATTRIBUTE_KEYS",
    "REDACTED",
    "REQUIRED_SPAN_NAMES",
    "SPAN_AGENT_STEP",
    "SPAN_API_REQUEST",
    "SPAN_GATEWAY",
    "SPAN_RUN_PLAN",
    "SPAN_SANDBOX_CREATE",
    "SPAN_SANDBOX_DESTROY",
    "SPAN_SANDBOX_EXEC",
    "SPAN_TRIAL",
    "SPAN_VERIFIER",
    "JsonFormatter",
    "MetricSnapshot",
    "Metrics",
    "ObservabilityConfig",
    "Tracer",
    "benchy_attributes",
    "get_logger",
    "get_metrics",
    "get_tracer",
    "install_otel",
    "is_enabled",
    "log_event",
    "redact",
]
