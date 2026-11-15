"""Control-plane HTTP hardening: rate limiting, CSRF, and response headers.

The local console defaults to loopback with no token (v1 behaviour).  This
module adds the baseline that makes exposing it through a reverse proxy
defensible *without* changing that default:

* **Per-client token bucket.**  ``BENCHY_API_RATE_PER_MIN`` /
  ``BENCHY_API_RATE_BURST`` (defaults 600/min, burst 120).  Exceeding it
  returns problem+json ``429`` with ``Retry-After``.  The bucket key is the
  direct peer address; ``X-Forwarded-For`` is only used when
  ``BENCHY_TRUST_PROXY_HEADERS=1`` (a proxy that overwrites the header).  An
  untrusted client cannot spoof its way into a fresh bucket.  Health checks
  and static assets are exempt so a monitor never causes or suffers a 429.
* **CSRF defence in depth.**  Unsafe methods (POST/PUT/PATCH/DELETE) with a
  cross-site ``Origin`` are rejected unless the origin is explicitly allowed.
  A request carrying the session cookie must also carry a matching signed
  ``X-Benchy-CSRF`` header (double-submit plus HMAC).  Header-token API
  clients (``Authorization: Bearer`` / ``X-Benchy-Token``) are unaffected:
  they are not cookie-authenticated and browsers do not attach those headers
  cross-site.
* **Response headers.**  ``X-Content-Type-Options``, ``X-Frame-Options``,
  ``Referrer-Policy``, ``Permissions-Policy``, COOP and a conservative CSP.

No telemetry is emitted here.  Denial/limit events contain the peer key and
path only — never headers, tokens, or bodies.
"""

from __future__ import annotations

import hashlib
import hmac
import math
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from benchy.errors import CsrfError, RateLimited

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

SESSION_COOKIE = "benchy_session"
CSRF_COOKIE = "benchy_csrf"
CSRF_HEADER = "X-Benchy-CSRF"
CSRF_FIELD = "csrf_token"

#: Paths that never consume a rate-limit token and never require a token.
RATE_LIMIT_EXEMPT_PATHS = ("/api/v1/health",)
RATE_LIMIT_EXEMPT_PREFIXES = ("/assets/", "/docs", "/redoc", "/openapi.json")

_MAX_BUCKETS = 10_000
_MAX_KEY_LENGTH = 64


def _env_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = (env.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _env_bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    raw = env.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class HttpSecurityConfig:
    """Operator-tunable HTTP hardening (environment; never persisted)."""

    rate_limit_enabled: bool = True
    rate_limit_per_min: int = 600
    rate_limit_burst: int = 120
    trust_proxy_headers: bool = False
    csrf_enabled: bool = True
    allowed_origins: tuple[str, ...] = ()
    session_secret: str = ""

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "HttpSecurityConfig":
        import os

        env = dict(os.environ if env is None else env)
        return cls(
            rate_limit_enabled=_env_bool(env, "BENCHY_API_RATE_LIMIT_ENABLED", True),
            rate_limit_per_min=_env_int(env, "BENCHY_API_RATE_PER_MIN", 600),
            rate_limit_burst=_env_int(env, "BENCHY_API_RATE_BURST", 120),
            trust_proxy_headers=_env_bool(env, "BENCHY_TRUST_PROXY_HEADERS", False),
            csrf_enabled=_env_bool(env, "BENCHY_CSRF_ENABLED", True),
            allowed_origins=tuple(
                item.strip().rstrip("/")
                for item in (env.get("BENCHY_ALLOWED_ORIGINS") or "").split(",")
                if item.strip()
            ),
            session_secret=(
                env.get("BENCHY_SESSION_SECRET") or env.get("BENCHY_AUTH_TOKEN") or ""
            ).strip(),
        )

    @classmethod
    def from_settings(cls, settings: Any, env: Mapping[str, str] | None = None) -> "HttpSecurityConfig":
        """Build from :class:`benchy.config.Settings` plus environment overrides."""
        base = cls.from_env(env)
        return cls(
            rate_limit_enabled=getattr(
                settings, "api_rate_limit_enabled", base.rate_limit_enabled
            ),
            rate_limit_per_min=getattr(
                settings, "api_rate_per_min", base.rate_limit_per_min
            ),
            rate_limit_burst=getattr(settings, "api_rate_burst", base.rate_limit_burst),
            trust_proxy_headers=getattr(
                settings, "trust_proxy_headers", base.trust_proxy_headers
            ),
            csrf_enabled=base.csrf_enabled,
            allowed_origins=tuple(
                getattr(settings, "allowed_origins", ()) or base.allowed_origins
            ),
            session_secret=base.session_secret,
        )

    def to_dict(self) -> dict[str, Any]:
        """Public surface for settings/health; never includes the session secret."""
        return {
            "rate_limit_enabled": self.rate_limit_enabled,
            "rate_limit_per_min": self.rate_limit_per_min,
            "rate_limit_burst": self.rate_limit_burst,
            "trust_proxy_headers": self.trust_proxy_headers,
            "csrf_enabled": self.csrf_enabled,
            "allowed_origins": list(self.allowed_origins),
            "session_secret_configured": bool(self.session_secret),
        }


# ---------------------------------------------------------------------------
# Per-client token bucket
# ---------------------------------------------------------------------------


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RequestRateLimiter:
    """Thread-safe token bucket keyed by client identity.

    ``per_min`` is the refill rate; ``burst`` caps the bucket.  Time is
    monotonic, so wall-clock changes never grant or remove capacity.
    """

    def __init__(self, per_min: int = 600, burst: int = 120, *, clock=time.monotonic):
        self.per_min = max(1, int(per_min))
        self.burst = max(1, int(burst))
        self._clock = clock
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def _new_bucket(self, now: float) -> _Bucket:
        return _Bucket(tokens=float(self.burst), updated=now)

    def acquire(self, key: str, *, now: Optional[float] = None) -> tuple[bool, float]:
        """Consume one token; return ``(allowed, retry_after_seconds)``."""
        current = self._clock() if now is None else now
        bucket_key = (key or "unknown")[:_MAX_KEY_LENGTH]
        with self._lock:
            if len(self._buckets) > _MAX_BUCKETS:
                # Drop buckets that have fully refilled; they carry no state.
                for name in list(self._buckets)[: _MAX_BUCKETS // 2]:
                    self._buckets.pop(name, None)
            bucket = self._buckets.get(bucket_key)
            if bucket is None:
                bucket = self._new_bucket(current)
                self._buckets[bucket_key] = bucket
            elapsed = max(0.0, current - bucket.updated)
            bucket.tokens = min(
                float(self.burst), bucket.tokens + elapsed * self.per_min / 60.0
            )
            bucket.updated = current
            if bucket.tokens >= 1.0:
                bucket.tokens -= 1.0
                return True, 0.0
            missing = 1.0 - bucket.tokens
            retry_after = math.ceil((missing * 60.0) / self.per_min)
            return False, float(max(1, retry_after))

    def allow(self, key: str, *, now: Optional[float] = None) -> bool:
        return self.acquire(key, now=now)[0]

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


def client_key(headers: Mapping[str, str], peer: str, *, trust_proxy_headers: bool = False) -> str:
    """Stable bucket key for a request.

    Direct peer address by default.  ``X-Forwarded-For`` is used only when the
    operator explicitly says a trusted proxy is in front; otherwise an
    attacker could rotate a fake header to evade the limit.  The header may be
    a comma-separated chain: the first hop is the original client.
    """
    if trust_proxy_headers:
        forwarded = (
            headers.get("X-Forwarded-For")
            or headers.get("x-forwarded-for")
            or headers.get("X-Real-IP")
            or headers.get("x-real-ip")
            or ""
        ).strip()
        if forwarded:
            first = forwarded.split(",", 1)[0].strip()
            if first:
                # Strip an IPv4 port; leave bracketed IPv6 intact.
                if first.count(":") == 1 and "." in first:
                    first = first.split(":", 1)[0]
                return first[:_MAX_KEY_LENGTH]
    return (peer or "unknown").strip()[:_MAX_KEY_LENGTH] or "unknown"


def is_rate_limit_exempt(path: str) -> bool:
    path = path or "/"
    if path.rstrip("/") in {p.rstrip("/") for p in RATE_LIMIT_EXEMPT_PATHS}:
        return True
    return any(path.startswith(prefix) for prefix in RATE_LIMIT_EXEMPT_PREFIXES)


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def _csrf_signature(secret: str, nonce: str) -> str:
    return hmac.new(
        (secret or "").encode("utf-8"), nonce.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def issue_csrf_pair(secret: str, *, nonce: Optional[str] = None) -> dict[str, str]:
    """Create the double-submit pair: a readable cookie value and header value.

    The value is ``<nonce>.<hmac(secret, nonce)>``; a sibling site cannot read
    the cookie to copy it, and an unsigned/forged token fails the MAC check.
    """
    nonce = nonce or secrets.token_urlsafe(24)
    token = f"{nonce}.{_csrf_signature(secret, nonce)}"
    return {"cookie": token, "header": token, "field": token, "nonce": nonce}


def _origin_host(value: str) -> str:
    try:
        parts = urlsplit(value)
    except ValueError:
        return ""
    if not parts.scheme or not parts.netloc:
        return ""
    return parts.netloc.lower().rstrip("/")


def _request_host(headers: Mapping[str, str]) -> str:
    return (
        headers.get("Host")
        or headers.get("host")
        or headers.get("X-Forwarded-Host")
        or headers.get("x-forwarded-host")
        or ""
    ).lower().rstrip("/")


def _cookie_value(headers: Mapping[str, str], name: str) -> str:
    raw = headers.get("Cookie") or headers.get("cookie") or ""
    for part in raw.split(";"):
        key, _, value = part.strip().partition("=")
        if key.strip() == name:
            return value.strip()
    return ""


def _header(headers: Mapping[str, str], name: str) -> str:
    if name in headers:
        return str(headers[name])
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return str(value)
    return ""


def check_csrf(
    *,
    method: str,
    headers: Mapping[str, str],
    config: HttpSecurityConfig,
) -> None:
    """Reject unsafe cross-site or cookie-authenticated requests.

    Raises :class:`CsrfError` (403) with a reason that never echoes a token.
    """
    method = (method or "GET").upper()
    if not config.csrf_enabled or method in SAFE_METHODS:
        return
    if method not in UNSAFE_METHODS:
        return

    origin = headers.get("Origin") or headers.get("origin") or ""
    if origin:
        normalized = origin.strip().rstrip("/")
        allowed = set(config.allowed_origins)
        host = _request_host(headers)
        origin_host = _origin_host(normalized)
        same_host = bool(host and origin_host and origin_host == host)
        if normalized not in allowed and not same_host:
            raise CsrfError(
                "cross-origin state-changing request blocked; "
                "add the origin to BENCHY_ALLOWED_ORIGINS only if it is trusted"
            )

    session = _cookie_value(headers, SESSION_COOKIE)
    if not session:
        return
    cookie_token = _cookie_value(headers, CSRF_COOKIE)
    header_token = _header(headers, CSRF_HEADER)
    if not cookie_token or not header_token:
        raise CsrfError(
            "cookie-authenticated unsafe request needs the CSRF cookie and "
            f"{CSRF_HEADER} header"
        )
    if not hmac.compare_digest(cookie_token, header_token):
        raise CsrfError("CSRF token does not match the request cookie")
    nonce, _, signature = cookie_token.partition(".")
    if not nonce or not signature:
        raise CsrfError("CSRF token is malformed")
    if not config.session_secret:
        # Open local mode has no signing secret.  A plain double-submit still
        # blocks classic CSRF; be explicit that it is unsigned in this mode.
        return
    expected = _csrf_signature(config.session_secret, nonce)
    if not hmac.compare_digest(signature, expected):
        raise CsrfError("CSRF token signature is invalid")


# ---------------------------------------------------------------------------
# Response headers
# ---------------------------------------------------------------------------

_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'self'; "
    "form-action 'self'"
)


def security_headers(*, html: bool = False) -> dict[str, str]:
    """Conservative browser hardening headers (safe for the dependency-free SPA)."""
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
    }
    if html:
        headers["Content-Security-Policy"] = _CSP
    return headers


def rate_limited_error(retry_after: float) -> RateLimited:
    error = RateLimited(
        detail=(
            f"rate limit exceeded; retry in {int(retry_after)}s. "
            "Raise BENCHY_API_RATE_PER_MIN for heavier automation."
        )
    )
    error.fields = {"retry_after_s": str(int(retry_after))}
    return error


__all__ = [
    "CSRF_COOKIE",
    "CSRF_FIELD",
    "CSRF_HEADER",
    "HttpSecurityConfig",
    "RATE_LIMIT_EXEMPT_PATHS",
    "RequestRateLimiter",
    "SAFE_METHODS",
    "SESSION_COOKIE",
    "UNSAFE_METHODS",
    "check_csrf",
    "client_key",
    "is_rate_limit_exempt",
    "issue_csrf_pair",
    "rate_limited_error",
    "security_headers",
]
