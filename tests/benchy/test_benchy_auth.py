"""OSS-011: auth, rate-limit, CSRF, and browser-hardening regression tests.

The local console is loopback-only and local-open by default. These tests pin
the behaviour that matters when it is put behind a reverse proxy:

* a configured ``BENCHY_AUTH_TOKEN`` is required for API calls, health/docs
  stay exempt, and the token value never appears in an error body;
* the per-client bucket returns problem+json 429 with ``Retry-After`` and does
  not trust a spoofed ``X-Forwarded-For`` unless configured;
* cross-site unsafe requests and cookie-authenticated mutations without the
  signed double-submit pair are rejected;
* response headers are present on HTML and API responses.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from benchy.api import create_app
from benchy.http_security import (
    CSRF_COOKIE,
    CSRF_HEADER,
    SESSION_COOKIE,
    HttpSecurityConfig,
    RequestRateLimiter,
    check_csrf,
    client_key,
    is_rate_limit_exempt,
    issue_csrf_pair,
    security_headers,
)
from benchy.errors import CsrfError, RateLimited


def _app(context):
    return create_app(context.settings, context=context, start_worker=False)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


def test_token_is_required_except_health_and_docs(context, monkeypatch):
    token = "test-token-0123456789abcdef"
    monkeypatch.setenv("BENCHY_AUTH_TOKEN", token)
    with TestClient(_app(context)) as client:
        assert client.get("/api/v1/health").status_code == 200
        assert client.get("/openapi.json").status_code == 200

        denied = client.get("/api/v1/runs")
        assert denied.status_code == 403
        assert denied.headers["content-type"].startswith("application/problem+json")
        assert denied.json()["code"] == "POLICY_BLOCKED"
        assert token not in denied.text

        assert client.get(
            "/api/v1/runs", headers={"Authorization": f"Bearer {token}"}
        ).status_code == 200
        assert client.get(
            "/api/v1/runs", headers={"X-Benchy-Token": token}
        ).status_code == 200


def test_wrong_token_is_rejected_and_never_echoed(context, monkeypatch):
    monkeypatch.setenv("BENCHY_AUTH_TOKEN", "configured-token-value")
    with TestClient(_app(context)) as client:
        response = client.get(
            "/api/v1/runs", headers={"Authorization": "Bearer supplied-wrong-token"}
        )
        assert response.status_code == 403
        assert "supplied-wrong-token" not in response.text
        assert "configured-token-value" not in response.text


def test_local_open_preserves_v1_without_a_token(context, monkeypatch):
    monkeypatch.delenv("BENCHY_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("BENCHY_GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("BENCHY_GITHUB_CLIENT_SECRET", raising=False)
    with TestClient(_app(context)) as client:
        assert client.get("/api/v1/runs").status_code == 200


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


def test_api_rate_limit_returns_429_with_retry_after(context):
    context.settings.api_rate_per_min = 1
    context.settings.api_rate_burst = 1
    with TestClient(_app(context)) as client:
        assert client.get("/api/v1/models").status_code == 200
        limited = client.get("/api/v1/models")
        assert limited.status_code == 429
        assert limited.headers["content-type"].startswith("application/problem+json")
        assert limited.json()["code"] == "RATE_LIMITED"
        assert int(limited.headers["Retry-After"]) >= 1
        # Health is exempt: a monitor must not consume or suffer the bucket.
        assert client.get("/api/v1/health").status_code == 200


def test_rate_limit_can_be_disabled(context):
    context.settings.api_rate_limit_enabled = False
    context.settings.api_rate_per_min = 1
    context.settings.api_rate_burst = 1
    with TestClient(_app(context)) as client:
        for _ in range(3):
            assert client.get("/api/v1/models").status_code == 200


def test_token_bucket_refills_with_monotonic_clock():
    now = [100.0]
    limiter = RequestRateLimiter(per_min=60, burst=2, clock=lambda: now[0])
    assert limiter.acquire("a", now=now[0])[0] is True
    assert limiter.acquire("a", now=now[0])[0] is True
    allowed, retry_after = limiter.acquire("a", now=now[0])
    assert allowed is False
    assert retry_after >= 1
    now[0] += 1.0  # one token per second at 60/min
    assert limiter.acquire("a", now=now[0])[0] is True
    # A different client has its own bucket.
    assert limiter.acquire("b", now=now[0])[0] is True


def test_forwarded_for_is_ignored_unless_proxy_is_trusted():
    headers = {"X-Forwarded-For": "203.0.113.9, 10.0.0.1"}
    assert client_key(headers, "127.0.0.1") == "127.0.0.1"
    assert (
        client_key(headers, "127.0.0.1", trust_proxy_headers=True) == "203.0.113.9"
    )
    assert client_key({"X-Real-IP": "198.51.100.4"}, "127.0.0.1") == "127.0.0.1"
    # No peer information is still a stable key, never an exception.
    assert client_key({}, "") == "unknown"


def test_rate_limit_exemptions():
    assert is_rate_limit_exempt("/api/v1/health")
    assert is_rate_limit_exempt("/assets/app.js")
    assert is_rate_limit_exempt("/docs")
    assert not is_rate_limit_exempt("/api/v1/runs")


def test_429_error_carries_no_request_content():
    error = RateLimited("limit", fields={"retry_after_s": "5"})
    assert error.status == 429
    assert "token" not in error.detail.lower()


# ---------------------------------------------------------------------------
# CSRF
# ---------------------------------------------------------------------------


def test_cross_origin_mutation_is_rejected(context):
    with TestClient(_app(context)) as client:
        response = client.post(
            "/api/v1/sources",
            json={"repo_url": "fixture://demo-harness"},
            headers={"Origin": "https://evil.example"},
        )
        assert response.status_code == 403
        assert response.json()["code"] == "CSRF_BLOCKED"


def test_same_origin_mutation_is_allowed(context):
    with TestClient(_app(context)) as client:
        response = client.post(
            "/api/v1/sources",
            json={"repo_url": "fixture://demo-harness"},
            headers={"Origin": "http://testserver"},
        )
        assert response.status_code == 201, response.text


def test_allowed_origin_is_accepted(context):
    context.settings.allowed_origins = ("https://console.example.com",)
    with TestClient(_app(context)) as client:
        response = client.post(
            "/api/v1/sources",
            json={"repo_url": "fixture://demo-harness"},
            headers={"Origin": "https://console.example.com"},
        )
        assert response.status_code == 201, response.text


def test_cookie_authenticated_mutation_needs_csrf_pair(context):
    with TestClient(_app(context)) as client:
        denied = client.post(
            "/api/v1/sources",
            json={"repo_url": "fixture://demo-harness"},
            headers={"Cookie": f"{SESSION_COOKIE}=session-value"},
        )
        assert denied.status_code == 403
        assert denied.json()["code"] == "CSRF_BLOCKED"
        # The token value is never echoed back.
        assert "session-value" not in denied.text


def test_cookie_mutation_passes_with_signed_pair(context, monkeypatch):
    monkeypatch.setenv("BENCHY_SESSION_SECRET", "csrf-signing-secret")
    pair = issue_csrf_pair("csrf-signing-secret", nonce="fixed-nonce")
    with TestClient(_app(context)) as client:
        response = client.post(
            "/api/v1/sources",
            json={"repo_url": "fixture://demo-harness"},
            headers={
                "Cookie": f"{SESSION_COOKIE}=session-value; {CSRF_COOKIE}={pair['cookie']}",
                CSRF_HEADER: pair["header"],
            },
        )
        assert response.status_code == 201, response.text


def test_forged_csrf_signature_is_rejected():
    pair = issue_csrf_pair("real-secret", nonce="nonce")
    forged = pair["cookie"].split(".")[0] + "." + "0" * 64
    config = HttpSecurityConfig(session_secret="real-secret")
    headers = {
        "Cookie": f"{SESSION_COOKIE}=s; {CSRF_COOKIE}={forged}",
        CSRF_HEADER: forged,
    }
    with pytest.raises(CsrfError):
        check_csrf(method="POST", headers=headers, config=config)


def test_csrf_does_not_affect_safe_methods_or_header_auth():
    config = HttpSecurityConfig(session_secret="s")
    check_csrf(method="GET", headers={"Origin": "https://evil.example"}, config=config)
    check_csrf(
        method="POST",
        headers={
            "Authorization": "Bearer token",
            "Origin": "http://testserver",
            "Host": "testserver",
        },
        config=config,
    )


def test_csrf_token_pair_is_stable_and_non_repeating():
    first = issue_csrf_pair("secret")
    second = issue_csrf_pair("secret")
    assert first["nonce"] != second["nonce"]
    assert first["cookie"] != second["cookie"]


# ---------------------------------------------------------------------------
# Headers
# ---------------------------------------------------------------------------


def test_browser_security_headers(api_client):
    html = api_client.get("/")
    assert html.headers["X-Content-Type-Options"] == "nosniff"
    assert html.headers["X-Frame-Options"] == "DENY"
    assert html.headers["Referrer-Policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in html.headers["Content-Security-Policy"]
    api = api_client.get("/api/v1/health")
    assert api.headers["X-Content-Type-Options"] == "nosniff"
    assert "Content-Security-Policy" not in api.headers


def test_security_headers_do_not_weaken_existing_ones():
    headers = security_headers()
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert "frame-ancestors 'none'" in security_headers(html=True)["Content-Security-Policy"]


def test_http_security_config_reads_env_and_hides_the_secret():
    config = HttpSecurityConfig.from_env(
        {
            "BENCHY_API_RATE_LIMIT_ENABLED": "0",
            "BENCHY_API_RATE_PER_MIN": "42",
            "BENCHY_API_RATE_BURST": "7",
            "BENCHY_TRUST_PROXY_HEADERS": "1",
            "BENCHY_ALLOWED_ORIGINS": "https://console.example.com/",
            "BENCHY_AUTH_TOKEN": "configured-token",
        }
    )
    assert config.rate_limit_enabled is False
    assert config.rate_limit_per_min == 42
    assert config.rate_limit_burst == 7
    assert config.trust_proxy_headers is True
    assert config.allowed_origins == ("https://console.example.com",)
    assert config.session_secret == "configured-token"
    surface = config.to_dict()
    assert surface["session_secret_configured"] is True
    assert "configured-token" not in str(surface)
