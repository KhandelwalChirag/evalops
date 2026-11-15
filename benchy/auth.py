"""Authentication seam: local-open default, opt-in token, GitHub OAuth helper.

Local-first guarantee (v1): a single-user deployment on loopback needs no
credentials. When ``BENCHY_AUTH_TOKEN`` is unset, every request maps to a
local administrator principal and no check is enforced. Setting a token
turns enforcement on for every request except health/docs; a wrong or
missing token is rejected with a 401-style :class:`PolicyError`.

GitHub OAuth is a *helper*, not a green login: this module builds the
authorization URL and exchanges the auth code only when the operator has
configured ``BENCHY_GITHUB_CLIENT_ID`` / ``BENCHY_GITHUB_CLIENT_SECRET``.
Without those secrets the exchange raises honestly — it never returns a
fabricated access token.

Per-project isolation mirrors docs/benchy/09 §8: every read/write must be
scoped to a ``project_id`` and a principal may only touch the projects it
belongs to. Cross-project lookups fail as :class:`NotFound` (not 403) so a
caller cannot probe for the existence of another tenant's resources.

Audit events for auth changes are appended through the same event store
when a run context is supplied, and mirrored to ``<home>/audit/auth.jsonl``
so they survive even without a run row. Quotas/billing remain an honest
stub: ``check_quota`` is permissive locally and documents the cloud check
that a billing adapter must implement (no external vendor, D13).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from benchy.errors import NotFound, PolicyError, ValidationError

# ---------------------------------------------------------------------------
# Principals and configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Principal:
    """An authenticated caller.

    ``kind`` is ``local`` (loopback single-user), ``token`` (shared secret),
    or ``oauth`` (GitHub). ``project_ids`` empty means "all projects the
    operator owns" for the local admin; restricted principals carry an
    explicit allow-list. ``is_admin`` bypasses project scoping and is only
    ever true for the local default or an explicitly admin project member.
    """

    kind: str = "local"
    user_id: str = "local-admin"
    display_name: str = "local"
    project_ids: frozenset[str] = frozenset()
    is_admin: bool = True
    session_id: str = ""


LOCAL_PRINCIPAL = Principal()


@dataclass(frozen=True)
class AuthConfig:
    """Operator-supplied auth settings (environment only, never persisted)."""

    mode: str = "open"  # open | token | oauth
    auth_token: str = ""
    github_client_id: str = ""
    github_client_secret: str = ""
    github_redirect_uri: str = ""
    session_secret: str = ""
    session_ttl_s: int = 12 * 3600

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "AuthConfig":
        env = dict(os.environ if env is None else env)
        token = (env.get("BENCHY_AUTH_TOKEN") or "").strip()
        client_id = (env.get("BENCHY_GITHUB_CLIENT_ID") or "").strip()
        client_secret = (env.get("BENCHY_GITHUB_CLIENT_SECRET") or "").strip()
        redirect_uri = (env.get("BENCHY_GITHUB_REDIRECT_URI") or "").strip()
        session_secret = (
            env.get("BENCHY_SESSION_SECRET") or env.get("BENCHY_AUTH_TOKEN") or ""
        ).strip()
        try:
            ttl = int(env.get("BENCHY_SESSION_TTL_S") or 12 * 3600)
        except ValueError:
            ttl = 12 * 3600
        mode = "open"
        if token:
            mode = "token"
        elif client_id and client_secret:
            mode = "oauth"
        return cls(
            mode=mode,
            auth_token=token,
            github_client_id=client_id,
            github_client_secret=client_secret,
            github_redirect_uri=redirect_uri,
            session_secret=session_secret,
            session_ttl_s=ttl,
        )

    @property
    def enforcement_on(self) -> bool:
        return self.mode != "open"


def is_loopback_host(host: str) -> bool:
    return (host or "").strip().lower() in {"127.0.0.1", "::1", "localhost", ""}


# ---------------------------------------------------------------------------
# Token authentication (opt-in)
# ---------------------------------------------------------------------------


def constant_time_equal(a: str, b: str) -> bool:
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))


def authenticate_token(provided: str | None, config: AuthConfig) -> Principal:
    """Authenticate a bearer/shared token.

    In ``open`` mode (no ``BENCHY_AUTH_TOKEN``) this always returns the
    local admin — the v1 loopback default. In ``token`` mode a missing or
    wrong token raises :class:`PolicyError` (403) so callers can map it to
    a problem+json 401/403 response.
    """
    if not config.enforcement_on:
        return LOCAL_PRINCIPAL
    if not provided or not constant_time_equal(provided.strip(), config.auth_token):
        raise PolicyError("invalid or missing API token")
    return Principal(
        kind="token",
        user_id="token-operator",
        display_name="token",
        project_ids=frozenset(),
        is_admin=True,
    )


def _header_value(headers: Mapping[str, str], name: str) -> str:
    """Case-insensitive header lookup (ASGI/httpx lower-case names)."""
    if name in headers:
        return headers[name]
    lowered = name.lower()
    for key, value in headers.items():
        if str(key).lower() == lowered:
            return value
    return ""


def principal_from_headers(headers: Mapping[str, str], config: AuthConfig) -> Principal:
    """Resolve a principal from ``Authorization: Bearer …`` or ``X-Benchy-Token``."""
    if not config.enforcement_on:
        return LOCAL_PRINCIPAL
    auth = _header_value(headers, "Authorization")
    if auth.lower().startswith("bearer "):
        return authenticate_token(auth[7:].strip(), config)
    token = _header_value(headers, "X-Benchy-Token")
    return authenticate_token(token, config)


# ---------------------------------------------------------------------------
# Sessions (HMAC-signed, in-process; swap for a real store in cloud mode)
# ---------------------------------------------------------------------------


class SessionManager:
    """Issues and verifies short-lived signed session cookies/tokens.

    The token is ``base64url(user_id + "|" + exp + "|" + nonce + "|" +
    HMAC-SHA256(secret, payload))``. Verification never trusts the payload
    without recomputing the MAC. Revoked sessions are tracked in memory;
    a cloud deployment should back this with the store's ``settings_kv``
    or a dedicated sessions table.
    """

    def __init__(self, config: AuthConfig):
        self.config = config
        self._secret = (config.session_secret or config.auth_token or "benchy-local-dev-secret").encode()
        self._revoked: set[str] = set()

    def _sign(self, payload: str) -> str:
        return hmac.new(self._secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()

    def create(self, principal: Principal, *, ttl_s: int | None = None) -> str:
        exp = int(time.time()) + (ttl_s or self.config.session_ttl_s)
        nonce = secrets.token_hex(6)
        payload = f"{principal.user_id}|{exp}|{nonce}|{principal.kind}"
        body = base64.urlsafe_b64encode(payload.encode("utf-8")).decode("ascii").rstrip("=")
        return f"{body}.{self._sign(payload)}"

    def verify(self, token: str) -> Principal | None:
        try:
            body, sig = (token or "").split(".", 1)
        except ValueError:
            return None
        try:
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
        except Exception:
            return None
        if raw in self._revoked or not hmac.compare_digest(sig, self._sign(raw)):
            return None
        try:
            user_id, exp_s, _nonce, kind = raw.split("|")
            if int(exp_s) < int(time.time()):
                return None
        except ValueError:
            return None
        return Principal(kind=kind or "oauth", user_id=user_id, display_name=user_id,
                         project_ids=frozenset(), is_admin=False)

    def revoke(self, token: str) -> None:
        try:
            body, _sig = (token or "").split(".", 1)
            raw = base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
            self._revoked.add(raw)
        except Exception:
            raise ValidationError("invalid session token")

    def principal_for(self, token: str) -> Principal:
        principal = self.verify(token)
        if principal is None:
            raise PolicyError("invalid or expired session")
        return principal


# ---------------------------------------------------------------------------
# GitHub OAuth helper (honest stub: no secrets → no token)
# ---------------------------------------------------------------------------

GITHUB_AUTH_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"

GITHUB_SCOPE = "read:user user:email"


def github_authorization_url(
    config: AuthConfig, *, redirect_uri: str = "", scope: str = GITHUB_SCOPE, state: str = ""
) -> str:
    """Build the GitHub authorization URL. Requires a configured client id."""
    if not config.github_client_id:
        raise ValidationError(
            "GitHub OAuth is not configured: set BENCHY_GITHUB_CLIENT_ID and "
            "BENCHY_GITHUB_CLIENT_SECRET"
        )
    params = {
        "client_id": config.github_client_id,
        "scope": scope,
        "state": state or secrets.token_urlsafe(12),
    }
    target = redirect_uri or config.github_redirect_uri
    if target:
        params["redirect_uri"] = target
    return GITHUB_AUTH_URL + "?" + urllib.parse.urlencode(params)


def exchange_github_code(
    config: AuthConfig,
    code: str,
    *,
    redirect_uri: str = "",
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Exchange an auth code for an access token (real GitHub call).

    Raises honestly when client secrets are absent — it never fabricates a
    token. Network errors propagate as ``RuntimeError`` with the upstream
    detail so the caller can audit and surface them.
    """
    if not config.github_client_id or not config.github_client_secret:
        raise ValidationError(
            "GitHub OAuth is not configured: set BENCHY_GITHUB_CLIENT_ID and "
            "BENCHY_GITHUB_CLIENT_SECRET before exchanging a code"
        )
    if not code:
        raise ValidationError("GitHub auth code is required")
    payload = urllib.parse.urlencode(
        {
            "client_id": config.github_client_id,
            "client_secret": config.github_client_secret,
            "code": code,
            "redirect_uri": redirect_uri or config.github_redirect_uri,
        }
    ).encode("utf-8")
    request = urllib.request.Request(
        GITHUB_TOKEN_URL,
        data=payload,
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            data = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - surface honestly
        raise RuntimeError(f"GitHub token exchange failed: {exc}") from exc
    if not data.get("access_token"):
        raise ValidationError(f"GitHub token exchange failed: {data.get('error_description', data.get('error', 'unknown error'))}")
    return data


def fetch_github_user(access_token: str, *, timeout_s: float = 15.0) -> dict[str, Any]:
    """Fetch the GitHub user profile for an access token (real API call)."""
    if not access_token:
        raise ValidationError("GitHub access token is required")
    request = urllib.request.Request(
        GITHUB_USER_URL,
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/vnd.github+json",
                 "User-Agent": "benchy-auth/1"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"GitHub user fetch failed: {exc}") from exc


def principal_from_github_user(user: Mapping[str, Any], *, project_ids: set[str] | None = None) -> Principal:
    login = str(user.get("login") or "")
    if not login:
        raise ValidationError("GitHub response has no login")
    return Principal(
        kind="oauth",
        user_id=f"github:{login}",
        display_name=login,
        project_ids=frozenset(project_ids or set()),
        is_admin=False,
    )


# ---------------------------------------------------------------------------
# Per-project isolation (09 §8)
# ---------------------------------------------------------------------------


def assert_project_access(principal: Principal, project_id: str) -> None:
    """Ensure a principal may touch ``project_id`` (raises on denial)."""
    if principal.is_admin and not principal.project_ids:
        return
    if project_id and project_id in principal.project_ids:
        return
    raise PolicyError(f"no access to project {project_id}")


def filter_projects(principal: Principal, projects: list[Any]) -> list[Any]:
    """Restrict a project listing to the principal's allow-list."""
    if principal.is_admin and not principal.project_ids:
        return list(projects)
    return [p for p in projects if getattr(p, "project_id", "") in principal.project_ids]


def get_run_for_principal(store: Any, principal: Principal, run_id: str) -> Any:
    """Fetch a run only if the principal owns its project.

    Cross-project reads raise :class:`NotFound` (never 403) so a caller
    cannot distinguish "missing" from "owned by another tenant".
    """
    run = store.get_run(run_id)
    if principal.is_admin and not principal.project_ids:
        return run
    if run.project_id not in principal.project_ids:
        raise NotFound(f"run not found: {run_id}")
    return run


def list_runs_for_principal(store: Any, principal: Principal, **filters: Any) -> list[Any]:
    """List runs scoped to the principal. Admin sees the unscoped list."""
    runs = store.list_runs(**filters)
    if principal.is_admin and not principal.project_ids:
        return runs
    return [r for r in runs if r.project_id in principal.project_ids]


# ---------------------------------------------------------------------------
# Quotas (honest stub — billing is Phase 4+, D13: no external vendor)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QuotaPolicy:
    max_trials_per_run: int = 10_000
    max_cost_usd_per_run: float | None = 5_000.0
    max_runs_per_project_per_day: int = 1_000

    def to_dict(self) -> dict[str, Any]:
        return {
            "max_trials_per_run": self.max_trials_per_run,
            "max_cost_usd_per_run": self.max_cost_usd_per_run,
            "max_runs_per_project_per_day": self.max_runs_per_project_per_day,
            "enforced": False,
            "note": "Local default is permissive; a cloud billing adapter must enforce these.",
        }


def check_quota(policy: QuotaPolicy, *, triangles: int = 0, cost_usd: float = 0.0, runs_today: int = 0) -> None:
    """Local check — permissive by design.

    The interface is stable so a cloud adapter can enforce real quotas
    without changing callers. Locally it only rejects obviously abusive
    values (negative cost) and otherwise no-ops.
    """
    if cost_usd < 0:
        raise ValidationError("quota check: cost cannot be negative")
    return None


# ---------------------------------------------------------------------------
# Audit for auth changes
# ---------------------------------------------------------------------------


def _audit_path(home: Path | None = None) -> Path:
    base = Path(home or os.environ.get("BENCHY_HOME") or (Path.home() / ".benchy"))
    return base / "audit" / "auth.jsonl"


def audit_auth_change(
    *,
    principal: Principal,
    action: str,
    target: str = "",
    detail: str = "",
    store: Any | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Record an auth-change audit event (event store + JSONL mirror).

    Mirrors the 09 §9 requirement that auth changes are auditable. When a
    ``store`` and ``run_id`` are supplied an ``auth.changed`` event is
    appended to that run's event log; the JSONL mirror is always written
    under ``<BENCHY_HOME>/audit/auth.jsonl`` (best-effort — an audit write
    failure must not break the auth operation, but the attempt is returned).
    """
    record = {
        "ts": time.time(),
        "action": action,
        "actor": {"kind": principal.kind, "user_id": principal.user_id},
        "target": target,
        "detail": detail,
    }
    if store is not None and run_id:
        try:
            store.append_event(run_id, "auth.changed", record)
        except Exception:
            pass
    try:
        path = _audit_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
    except OSError:
        pass
    return record


# ---------------------------------------------------------------------------
# FastAPI / Starlette integration (additive — wire in api.py when ready)
# ---------------------------------------------------------------------------

_EXEMPT_PATHS = ("/api/v1/health", "/openapi.json", "/docs", "/redoc", "/")

try:  # FastAPI is a hard dep of the product; import lazily for tests that skip it.
    from fastapi import Request  # type: ignore
except Exception:  # pragma: no cover
    Request = None  # type: ignore


def require_auth(request: Any, config: AuthConfig | None = None) -> Principal:
    """FastAPI dependency body: resolve the principal or raise 401.

    Usage (to be wired by the orchestrator in ``benchy/api.py``)::

        @app.get("/api/v1/runs")
        def list_runs(request: Request, principal=Depends(require_auth)):
            ...
    """
    config = config or AuthConfig.from_env()
    if not config.enforcement_on:
        return LOCAL_PRINCIPAL
    path = getattr(getattr(request, "url", None), "path", "") or ""
    if path in _EXEMPT_PATHS or path.startswith("/assets/"):
        return LOCAL_PRINCIPAL
    return principal_from_headers(dict(getattr(request, "headers", {}) or {}), config)


def make_auth_dependency(config: AuthConfig | None = None):
    """Return a FastAPI ``Depends``-compatible dependency (additive seam)."""
    cfg = config or AuthConfig.from_env()

    def dep(request: Any) -> Principal:
        return require_auth(request, cfg)

    return dep


__all__ = [
    "AuthConfig",
    "LOCAL_PRINCIPAL",
    "PolicyNotConfigured",
    "Principal",
    "SessionManager",
    "audit_auth_change",
    "assert_project_access",
    "authenticate_token",
    "check_quota",
    "constant_time_equal",
    "exchange_github_code",
    "fetch_github_user",
    "filter_projects",
    "get_run_for_principal",
    "github_authorization_url",
    "is_loopback_host",
    "list_runs_for_principal",
    "make_auth_dependency",
    "principal_from_github_user",
    "principal_from_headers",
    "require_auth",
]

# Backwards-tolerant aliases documented for orchestrator wiring.
PolicyNotConfigured = ValidationError
