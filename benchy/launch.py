"""Launch helpers shared by the CLI, the server banner, and ``benchy doctor``."""

from __future__ import annotations

from benchy.config import Settings

_WILDCARD_HOSTS = {"", "*", "0.0.0.0", "::", "[::]", "0:0:0:0:0:0:0:0"}


def _is_wildcard_host(host: str) -> bool:
    return host.strip().lower() in _WILDCARD_HOSTS


def dashboard_url(
    settings: Settings,
    *,
    host: str | None = None,
    port: int | None = None,
) -> str:
    """Return the browser URL for the live dashboard.

    ``BENCHY_PUBLIC_URL`` wins when configured (for a reverse proxy or a hosted
    instance). Otherwise the URL is built from the bind host and port. A
    wildcard bind address is not browsable, so it is advertised as loopback.
    """
    public = (settings.public_url or "").strip()
    if public:
        return public.rstrip("/") + "/"

    resolved_host = (host if host is not None else settings.host or "127.0.0.1").strip()
    if _is_wildcard_host(resolved_host):
        resolved_host = "127.0.0.1"
    if ":" in resolved_host and not resolved_host.startswith("["):
        resolved_host = f"[{resolved_host}]"
    resolved_port = int(port if port is not None else settings.port)
    return f"http://{resolved_host}:{resolved_port}/"


def dashboard_source(
    settings: Settings,
    *,
    host: str | None = None,
) -> str:
    """Describe where the advertised URL came from: public URL or local bind."""
    if (settings.public_url or "").strip():
        return "public_url"
    if _is_wildcard_host(host if host is not None else settings.host):
        return "loopback"
    return "bind"
