"""Provider/key validation UX (OSS-016).

Three related jobs live here:

1. **Test connection** — validate the provider/model/base-URL *shape* first,
   then probe the provider catalog and one minimal chat completion.  The probe
   reuses :class:`benchy.model_preflight.ModelPreflight` (same transport and
   failure classes) but skips latency measurement and never persists metadata.
2. **Key lifecycle** — rotate, replace, and delete an endpoint key.  A pasted
   key is written through :mod:`benchy.secrets` as an atomic ``0600`` file
   (``secret-file://secrets/endpoints/<id>.key``); an environment variable is
   stored as ``env://NAME``.  The value is never returned, logged, or stored in
   SQLite.
3. **Safe status/audit** — expose only booleans and reference kinds, and mirror
   every key mutation to ``<BENCHY_HOME>/audit/keys.jsonl`` without a value.

The HTTP transport is injectable, so tests exercise every failure class
(401/403/404/timeout/unreachable/model_not_listed) without a network call.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional

from benchy.domain import ModelEndpoint, ModelInfo, ModelRef
from benchy.errors import NotFound, SecretError, ValidationError
from benchy.model_preflight import DEFAULT_TIMEOUT_S, ModelPreflight
from benchy.secrets import (
    describe_secret_ref,
    read_secret_file,
    resolve_secret_file,
    validate_secret_ref,
    write_secret_file,
)

#: Keys pasted through the UI/API are managed by Benchy under this prefix.
ENDPOINT_KEY_DIR = "secrets/endpoints"
#: One JSONL line per key mutation; never contains a credential value.
KEY_AUDIT_FILE = "audit/keys.jsonl"

_MAX_KEY_LENGTH = 8_192
_MAX_MODEL_ID_LENGTH = 300
_MAX_BASE_URL_LENGTH = 2_000
_PROVIDER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_ENV_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_MODEL_RE = re.compile(r"^[^\s\x00-\x1f\x7f]{%d,%d}$" % (1, _MAX_MODEL_ID_LENGTH))
_KEY_LOCK = threading.RLock()

#: Human copy for every connection outcome. ``{provider}``/``{model}``/``{detail}``
#: are filled from validated, non-secret values only.
_CONNECTION_COPY: dict[str, dict[str, Any]] = {
    "pass": {
        "title": "Connection OK",
        "action": "Start the evaluation. The run preflight repeats the catalog and chat checks before queueing work.",
        "retryable": False,
    },
    "warn": {
        "title": "Connection works with a warning",
        "action": "Review the warning before starting; a run may still refuse the model.",
        "retryable": False,
    },
    "unauthorized": {
        "title": "The provider rejected this key (HTTP 401)",
        "action": "Check that the key belongs to {provider} and has not been revoked. Paste a new key or update the environment variable.",
        "retryable": False,
    },
    "forbidden": {
        "title": "This key is not allowed to use {model} (HTTP 403)",
        "action": "Check the provider account's model access for {model}, or ask the provider to enable it.",
        "retryable": False,
    },
    "not_found": {
        "title": "The provider endpoint or model was not found (HTTP 404)",
        "action": "Check that the base URL ends in the provider's API version path (usually /v1) and that the model id matches one the provider offers.",
        "retryable": False,
    },
    "timeout": {
        "title": "The provider did not answer in time",
        "action": "Check the network or proxy, then retry. Benchy will not start a run that cannot answer.",
        "retryable": True,
    },
    "unreachable": {
        "title": "The provider is unreachable",
        "action": "Check the base URL host, DNS, and proxy settings, then retry.",
        "retryable": True,
    },
    "rate_limited": {
        "title": "The provider rate-limited the connection test (HTTP 429)",
        "action": "Wait a moment and retry. The key was not judged invalid.",
        "retryable": True,
    },
    "provider_error": {
        "title": "The provider returned a server error",
        "action": "Retry; if it persists, check the provider's status page. Benchy does not treat a provider outage as a bad key.",
        "retryable": True,
    },
    "invalid_response": {
        "title": "The provider sent an unreadable response",
        "action": "Confirm this is an OpenAI-compatible endpoint that serves GET /models and POST /chat/completions.",
        "retryable": False,
    },
    "model_not_listed": {
        "title": "The model is not in the provider catalog",
        "action": "The endpoint is reachable but does not list {model}. Pick a model the provider offers or confirm the exact id.",
        "retryable": False,
    },
    "missing_key": {
        "title": "No API key resolved",
        "action": "{detail}",
        "retryable": False,
    },
    "config_error": {
        "title": "Connection settings need a fix",
        "action": "{detail}",
        "retryable": False,
    },
}


@dataclass
class ConnectionInput:
    """One test-connection request.

    ``api_key`` is a value supplied for a single in-memory probe.  It is
    excluded from ``repr`` and is never persisted by this path.
    """

    endpoint_id: str = ""
    provider: str = ""
    model_id: str = ""
    model_ref: str = ""
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    api_key_env: str = ""
    timeout_s: float = DEFAULT_TIMEOUT_S

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "ConnectionInput":
        def text(name: str) -> str:
            value = data.get(name)
            return str(value).strip() if value is not None else ""

        timeout = data.get("timeout_s")
        try:
            timeout_s = float(timeout) if timeout is not None else DEFAULT_TIMEOUT_S
        except (TypeError, ValueError):
            timeout_s = DEFAULT_TIMEOUT_S
        return cls(
            endpoint_id=text("endpoint_id"),
            provider=text("provider"),
            model_id=text("model_id"),
            model_ref=text("model_ref"),
            base_url=text("base_url"),
            api_key=str(data.get("api_key") or ""),
            api_key_env=text("api_key_env"),
            timeout_s=min(max(1.0, timeout_s), 60.0),
        )


@dataclass
class _Target:
    endpoint: Optional[ModelEndpoint] = None
    provider: str = ""
    model_id: str = ""
    base_url: str = ""
    api_key_ref: str = ""
    api_key: str = field(default="", repr=False)
    key_source: str = "none"
    key_env: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def key_stored(self) -> bool:
        return self.key_source in {"env", "secret", "secret-file", "keyring"}


def _canonical_base_url(value: str) -> str:
    """Canonical form used only for equality checks (not for probing)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if raw.startswith("fake://"):
        return raw.rstrip("/").lower()
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return raw.rstrip("/")
    path = parts.path.rstrip("/")
    netloc = parts.netloc.lower()
    return urllib.parse.urlunsplit(
        (parts.scheme.lower(), netloc, path, "", "")
    )


def validate_base_url(value: str, *, provider: str) -> str:
    """Validate a base URL shape and return it without a trailing slash.

    Rejects non-HTTP schemes, embedded credentials, query/fragment strings,
    whitespace/control characters, and ``fake://`` for a live provider.  It does
    not make a network call.
    """
    raw = (value or "").strip()
    if not raw:
        raise ValidationError(
            "a base URL is required for this provider",
            fields={"base_url": "empty"},
        )
    if len(raw) > _MAX_BASE_URL_LENGTH:
        raise ValidationError(
            "base URL is too long",
            fields={"base_url": "too long"},
        )
    if re.search(r"[\s\x00-\x1f\x7f]", raw):
        raise ValidationError(
            "base URL must not contain whitespace or control characters",
            fields={"base_url": "whitespace"},
        )
    if raw.startswith("fake://"):
        if provider != "benchy-fake":
            raise ValidationError(
                "fake:// is only valid for the benchy-fake provider",
                fields={"base_url": "fake:// requires provider benchy-fake"},
            )
        if not raw[len("fake://") :].strip("/"):
            raise ValidationError(
                "fake:// base URL must name the fixture provider",
                fields={"base_url": "expected fake://benchy"},
            )
        return raw.rstrip("/")
    if not raw.startswith(("http://", "https://")):
        raise ValidationError(
            "base URL must start with http://, https://, or fake://",
            fields={"base_url": "unsupported scheme"},
        )
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError as exc:
        raise ValidationError(
            "base URL is not a valid URL",
            fields={"base_url": str(exc)[:200]},
        ) from exc
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValidationError(
            "base URL needs a scheme and host",
            fields={"base_url": "missing host"},
        )
    if parts.username is not None or parts.password is not None:
        raise ValidationError(
            "base URL must not contain credentials; use an API key reference instead",
            fields={"base_url": "embedded credentials are not allowed"},
        )
    if parts.query or parts.fragment:
        raise ValidationError(
            "base URL must not contain a query string or fragment",
            fields={"base_url": "remove ?...#..."},
        )
    return raw.rstrip("/")


def validate_model_id(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise ValidationError("a model id is required", fields={"model_id": "empty"})
    if not _MODEL_RE.match(raw):
        raise ValidationError(
            "model id must be non-empty and contain no whitespace or control characters",
            fields={"model_id": "invalid"},
        )
    return raw


def validate_raw_key(value: str) -> str:
    """Validate a pasted credential without echoing it.

    Values are kept in memory only by the test path; rotation writes them via
    :func:`benchy.secrets.write_secret_file`.
    """
    raw = (value or "").strip()
    if not raw:
        raise ValidationError("api_key is empty", fields={"api_key": "empty"})
    if len(raw) > _MAX_KEY_LENGTH:
        raise ValidationError("api_key is too long", fields={"api_key": "too long"})
    if re.search(r"[\s\x00-\x1f\x7f]", raw):
        raise ValidationError(
            "api_key must not contain whitespace or control characters",
            fields={"api_key": "whitespace"},
        )
    if "://" in raw:
        raise ValidationError(
            "api_key must be the key value, not a reference; use api_key_env or api_key_ref",
            fields={"api_key": "looks like a reference"},
        )
    return raw


class ProviderCheckService:
    """Connection checks and key lifecycle for the guided setup/provider UI."""

    def __init__(self, context: Any, *, transport: Any = None):
        self.context = context
        self.store = context.store
        self.settings = context.settings
        self._transport = transport

    # -- public -----------------------------------------------------------

    @property
    def transport(self) -> Any:
        if self._transport is not None:
            return self._transport
        preflight = getattr(self.context, "preflight", None)
        return getattr(preflight, "transport", None)

    def test_connection(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Validate shape and probe catalog + chat; never persist a pasted key."""
        started = time.perf_counter()
        data = ConnectionInput.from_mapping(payload)
        target = _Target()
        try:
            target = self._resolve_target(data)
        except ValidationError as exc:
            return self._shape_failure(
                exc.fields or {"target": exc.detail},
                target=target,
                detail=exc.detail,
                started=started,
            )

        if target.key_source in {"env", "secret", "secret-file", "keyring"} and not target.api_key:
            detail = self._missing_key_detail(target)
            return self._shape_failure(
                {"api_key": detail},
                target=target,
                detail=detail,
                started=started,
                failure_class="missing_key",
            )

        if not target.api_key and target.provider != "benchy-fake":
            target.warnings.append(
                "No key is configured for this test; the endpoint was probed without authorization."
            )

        model = ModelRef(
            endpoint_id=target.endpoint.endpoint_id if target.endpoint else "",
            model_id=target.model_id,
            label=target.model_id,
            provider=target.provider,
            base_url=target.base_url,
            api_key_ref=target.api_key_ref,
        )
        preflight = ModelPreflight(
            self.settings,
            self.store,
            transport=self.transport,
            timeout_s=data.timeout_s,
        )
        result = preflight.probe_connection(model, api_key_override=target.api_key)
        return self._success_result(result, target=target, started=started)

    def key_status(self, endpoint_id: str) -> dict[str, Any]:
        endpoint = self.store.get_endpoint(endpoint_id)
        ref = endpoint.api_key_ref
        meta = describe_secret_ref(ref)
        present = bool(self.settings.api_key_for(ref)) if ref else False
        warnings: list[str] = []
        if ref and not present:
            warnings.append(
                f"key reference {ref} resolves to no value right now; "
                "the provider call would be unauthenticated"
            )
        return {
            "endpoint_id": endpoint.endpoint_id,
            "provider": endpoint.provider,
            "key_present": present,
            "key_source": meta["kind"],
            "api_key_ref": ref,
            "api_key_env": meta["env"],
            "managed": bool(meta["managed"]),
            "can_rotate": endpoint.provider != "benchy-fake",
            "can_delete": bool(ref),
            "key_required": endpoint.provider != "benchy-fake",
            "warnings": warnings,
            "checked_at": time.time(),
        }

    def rotate_key(
        self,
        endpoint_id: str,
        *,
        api_key: str = "",
        api_key_env: str = "",
        api_key_ref: str = "",
        reason: str = "rotate endpoint key",
        actor: str = "local",
    ) -> dict[str, Any]:
        """Rotate/replace the key reference, storing a pasted value at ``0600``.

        Exactly one source may be supplied.  The operation is lock-protected and
        idempotent: rotating to the same reference (or re-writing the same
        value) returns ``changed: false`` and does not rewrite the file.
        """
        pasted = bool((api_key or "").strip())
        env = bool((api_key_env or "").strip())
        ref_supplied = bool((api_key_ref or "").strip())
        if sum((pasted, env, ref_supplied)) > 1:
            raise ValidationError(
                "supply exactly one of api_key, api_key_env, or api_key_ref",
                fields={"api_key": "only one key source is allowed"},
            )
        if not any((pasted, env, ref_supplied)):
            raise ValidationError(
                "api_key, api_key_env, or api_key_ref is required",
                fields={"api_key": "empty"},
            )

        with _KEY_LOCK:
            endpoint = self.store.get_endpoint(endpoint_id)
            old_ref = endpoint.api_key_ref
            warnings: list[str] = []
            changed = False
            file_removed = False
            if pasted:
                value = validate_raw_key(api_key)
                relative = f"{ENDPOINT_KEY_DIR}/{endpoint.endpoint_id}.key"
                new_ref = f"secret-file://{relative}"
                existing: Optional[str] = None
                try:
                    existing = read_secret_file(relative, home=self.settings.home)
                except SecretError:
                    existing = None
                changed = existing != value or old_ref != new_ref
                if changed:
                    write_secret_file(relative, value, home=self.settings.home)
                key_source = "secret-file"
                key_present = True
            elif env:
                name = (api_key_env or "").strip()
                if not _ENV_RE.match(name):
                    raise ValidationError(
                        "api_key_env must be a valid environment variable name",
                        fields={"api_key_env": "invalid"},
                    )
                new_ref = validate_secret_ref(f"env://{name}", allow_empty=False)
                changed = new_ref != old_ref
                key_source = "env"
                key_present = bool(self.settings.api_key_for(new_ref))
                if not key_present:
                    warnings.append(
                        f"environment variable {name} is not set in the API host environment"
                    )
            else:
                new_ref = validate_secret_ref(api_key_ref, allow_empty=False)
                changed = new_ref != old_ref
                key_source = str(describe_secret_ref(new_ref)["kind"])
                key_present = bool(self.settings.api_key_for(new_ref))
                if not key_present:
                    warnings.append(
                        f"key reference {new_ref} resolves to no value right now"
                    )

            if changed:
                payload = endpoint.to_dict()
                payload["api_key_ref"] = new_ref
                endpoint = type(endpoint).from_dict(payload)
                self.store.save_endpoint(endpoint)

            if old_ref and old_ref != new_ref:
                old_meta = describe_secret_ref(old_ref)
                if old_meta.get("managed"):
                    file_removed = self._remove_managed_key(str(old_ref))
                elif str(old_meta.get("kind")) == "secret-file":
                    warnings.append(
                        "the previous secret file was left in place because Benchy does not manage it"
                    )

            record = self._audit(
                "key.create" if not old_ref else "key.rotate",
                endpoint,
                changed=changed,
                key_source=key_source,
                reason=reason,
                actor=actor,
            )
            response = self.key_status(endpoint.endpoint_id)
            response.update(
                {
                    "changed": changed,
                    "rotated_at": time.time(),
                    "file_removed": file_removed,
                    "key_present": key_present,
                    "key_source": key_source,
                    "warnings": list(dict.fromkeys([*warnings, *response["warnings"]])),
                    "audit": {
                        "action": record["action"],
                        "at": record["ts"],
                    },
                }
            )
            return response

    def delete_key(
        self,
        endpoint_id: str,
        *,
        reason: str = "delete endpoint key",
        actor: str = "local",
    ) -> dict[str, Any]:
        """Remove the key reference (idempotent) and managed ``0600`` file."""
        with _KEY_LOCK:
            endpoint = self.store.get_endpoint(endpoint_id)
            old_ref = endpoint.api_key_ref
            warnings: list[str] = []
            file_removed = False
            if not old_ref:
                record = self._audit(
                    "key.delete",
                    endpoint,
                    changed=False,
                    key_source="none",
                    reason=reason,
                    actor=actor,
                )
                return {
                    "endpoint_id": endpoint.endpoint_id,
                    "provider": endpoint.provider,
                    "deleted": False,
                    "already_absent": True,
                    "changed": False,
                    "key_present": False,
                    "key_source": "none",
                    "api_key_ref": "",
                    "api_key_env": "",
                    "managed": False,
                    "file_removed": False,
                    "warnings": [],
                    "deleted_at": time.time(),
                    "audit": {"action": record["action"], "at": record["ts"]},
                }

            meta = describe_secret_ref(old_ref)
            payload = endpoint.to_dict()
            payload["api_key_ref"] = ""
            endpoint = type(endpoint).from_dict(payload)
            self.store.save_endpoint(endpoint)
            if meta.get("managed"):
                file_removed = self._remove_managed_key(old_ref)
            else:
                warnings.append(
                    "the referenced secret source was left in place; only the endpoint reference was removed"
                )
            record = self._audit(
                "key.delete",
                endpoint,
                changed=True,
                key_source=str(meta["kind"]),
                reason=reason,
                actor=actor,
            )
            return {
                "endpoint_id": endpoint.endpoint_id,
                "provider": endpoint.provider,
                "deleted": True,
                "already_absent": False,
                "changed": True,
                "key_present": False,
                "key_source": "none",
                "api_key_ref": "",
                "api_key_env": "",
                "managed": False,
                "file_removed": file_removed,
                "warnings": warnings,
                "deleted_at": time.time(),
                "audit": {"action": record["action"], "at": record["ts"]},
            }

    # -- target resolution ------------------------------------------------

    def _resolve_target(self, data: ConnectionInput) -> _Target:
        target = _Target()
        endpoint: Optional[ModelEndpoint] = None
        if data.endpoint_id:
            endpoint = self.store.get_endpoint(data.endpoint_id)

        model_ref = data.model_ref.strip()
        ref_endpoint = ""
        ref_model = ""
        if "::" in model_ref:
            ref_endpoint, ref_model = model_ref.split("::", 1)
            ref_endpoint = ref_endpoint.strip()
            ref_model = ref_model.strip()
        if ref_endpoint:
            if data.endpoint_id and ref_endpoint != data.endpoint_id:
                raise ValidationError(
                    "model_ref names a different endpoint than endpoint_id",
                    fields={"model_ref": f"expected an endpoint id {data.endpoint_id}"},
                )
            if endpoint is None:
                try:
                    endpoint = self.store.get_endpoint(ref_endpoint)
                except NotFound as exc:
                    raise ValidationError(
                        f"model_ref names an unknown endpoint: {ref_endpoint}",
                        fields={"model_ref": "unknown endpoint"},
                    ) from exc
        if endpoint is not None:
            target.endpoint = endpoint

        raw_provider = data.provider.strip().lower()
        provider = raw_provider or (endpoint.provider if endpoint is not None else "")
        known = self._known_providers()
        if not provider:
            raise ValidationError(
                "a provider is required",
                fields={"provider": "empty"},
            )
        if not _PROVIDER_RE.match(provider) or provider not in known:
            raise ValidationError(
                f"unsupported provider: {provider}",
                fields={
                    "provider": f"expected one of {', '.join(sorted(known))}",
                },
            )
        if endpoint is not None and provider != endpoint.provider:
            raise ValidationError(
                "provider does not match the selected endpoint",
                fields={
                    "provider": f"endpoint {endpoint.endpoint_id} uses {endpoint.provider}",
                },
            )

        raw_base = data.base_url.strip()
        if endpoint is not None and raw_base:
            if _canonical_base_url(raw_base) != _canonical_base_url(endpoint.base_url):
                raise ValidationError(
                    "base_url does not match the selected endpoint",
                    fields={"base_url": f"endpoint uses {endpoint.base_url}"},
                )
        base_url = raw_base or (endpoint.base_url if endpoint is not None else "")
        if not base_url:
            preset = self._provider_presets().get(provider, {})
            base_url = str(preset.get("base_url") or "")
        if provider == "benchy-fake":
            base_url = base_url or "fake://benchy"
        if not base_url:
            raise ValidationError(
                f"a base URL is required for provider {provider}",
                fields={"base_url": "empty"},
            )
        base_url = validate_base_url(base_url, provider=provider)
        self._warn_on_provider_base_mismatch(provider, base_url, target.warnings)

        model_id = data.model_id.strip() or ref_model
        if endpoint is not None:
            offered = [item.model_id for item in endpoint.models]
            if not model_id:
                if len(offered) == 1:
                    model_id = offered[0]
                elif not offered:
                    raise ValidationError(
                        "the selected endpoint has no models",
                        fields={"model_id": "endpoint has no models"},
                    )
                else:
                    raise ValidationError(
                        "choose a model id for this endpoint",
                        fields={"model_id": f"choose one of {', '.join(offered)}"},
                    )
            if model_id not in offered:
                raise ValidationError(
                    "model_id is not registered on the selected endpoint",
                    fields={"model_id": f"expected one of {', '.join(offered)}"},
                )
        model_id = validate_model_id(model_id)

        env_name = data.api_key_env.strip()
        key_ref = endpoint.api_key_ref if endpoint is not None else ""
        key_source = "none"
        api_key = ""
        if env_name:
            if not _ENV_RE.match(env_name):
                raise ValidationError(
                    "api_key_env must be a valid environment variable name",
                    fields={"api_key_env": "invalid"},
                )
            key_ref = f"env://{env_name}"
            key_source = "env"
            api_key = self.settings.api_key_for(key_ref)
            if data.api_key.strip():
                target.warnings.append(
                    "api_key_env takes precedence; the pasted api_key was not used or stored"
                )
        elif data.api_key.strip():
            key_source = "pasted"
            key_ref = ""
            api_key = validate_raw_key(data.api_key)
        elif key_ref:
            meta = describe_secret_ref(key_ref)
            key_source = str(meta["kind"] or "none")
            api_key = self.settings.api_key_for(key_ref)

        target.provider = provider
        target.model_id = model_id
        target.base_url = base_url
        target.api_key_ref = key_ref
        target.api_key = api_key
        target.key_source = key_source
        target.key_env = env_name
        return target

    def _known_providers(self) -> set[str]:
        known = set(self._provider_presets())
        for endpoint in self.store.list_endpoints():
            known.add(endpoint.provider)
        return known

    @staticmethod
    def _provider_presets() -> dict[str, dict[str, str]]:
        # Imported lazily to avoid a setup <-> provider_check import cycle.
        from benchy.setup import PROVIDER_PRESETS

        return PROVIDER_PRESETS

    def _warn_on_provider_base_mismatch(
        self, provider: str, base_url: str, warnings: list[str]
    ) -> None:
        preset = self._provider_presets().get(provider)
        if not preset or not preset.get("base_url") or base_url.startswith("fake://"):
            return
        expected = _canonical_base_url(str(preset["base_url"]))
        actual = _canonical_base_url(base_url)
        if expected and actual and expected != actual:
            warnings.append(
                f"base URL host differs from the {provider} preset; allowed for a proxy, "
                "but double-check it before starting a run"
            )

    # -- result shaping ---------------------------------------------------

    def _shape_failure(
        self,
        fields: Mapping[str, str],
        *,
        target: _Target,
        detail: str,
        started: float,
        failure_class: str = "config_error",
    ) -> dict[str, Any]:
        copy = _CONNECTION_COPY[failure_class]
        reasons = [f"{name}: {message}" for name, message in fields.items()]
        return {
            "ok": False,
            "verdict": "fail",
            "status": failure_class,
            "failure_class": failure_class,
            "title": str(copy["title"]),
            "detail": detail,
            "action": self._copy_text(copy["action"], target, detail),
            "retryable": bool(copy["retryable"]),
            "http_status": None,
            "checked_at": time.time(),
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "provider": target.provider,
            "model_id": target.model_id,
            "model_ref": (
                f"{target.endpoint.endpoint_id}::{target.model_id}"
                if target.endpoint is not None and target.model_id
                else target.model_id
            ),
            "endpoint_id": target.endpoint.endpoint_id if target.endpoint else "",
            "base_url": target.base_url,
            "key": self._key_public(target),
            "warnings": list(dict.fromkeys(target.warnings)),
            "disabled_reasons": reasons,
            "fields": dict(fields),
            "checks": [],
            "entitlement": {},
            "latency": {"measured": False},
        }

    def _success_result(
        self,
        result: Any,
        *,
        target: _Target,
        started: float,
    ) -> dict[str, Any]:
        failure_class = result.failure_class
        checks = [check.to_dict() for check in result.checks]
        http_status: Optional[int] = None
        for check in result.checks:
            if check.status == "fail" and check.http_status is not None:
                http_status = check.http_status
                break
        if http_status is None:
            for check in result.checks:
                if check.http_status is not None:
                    http_status = check.http_status
                    break
        verdict = result.verdict
        warnings = list(dict.fromkeys([*target.warnings, *result.warnings]))
        if not failure_class and warnings and verdict == "pass":
            verdict = "warn"
        copy = _CONNECTION_COPY.get(failure_class) or _CONNECTION_COPY[
            "pass" if verdict == "pass" else "warn"
        ]
        detail = self._scrub(str(result.reason), target)
        for check in checks:
            check["detail"] = self._scrub(str(check.get("detail") or ""), target)
        return {
            "ok": not failure_class,
            "verdict": verdict,
            "status": "connected" if not failure_class else failure_class,
            "failure_class": failure_class,
            "title": str(copy["title"]),
            "detail": detail,
            "action": self._copy_text(str(copy["action"]), target, detail),
            "retryable": bool(copy["retryable"]),
            "http_status": http_status,
            "checked_at": result.probed_at,
            "elapsed_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "provider": target.provider,
            "model_id": target.model_id,
            "model_ref": (
                f"{target.endpoint.endpoint_id}::{target.model_id}"
                if target.endpoint is not None
                else target.model_id
            ),
            "endpoint_id": target.endpoint.endpoint_id if target.endpoint else "",
            "base_url": target.base_url,
            "key": self._key_public(target),
            "warnings": warnings,
            "disabled_reasons": [],
            "fields": {},
            "checks": checks,
            "entitlement": dict(result.entitlement),
            "latency": dict(result.latency),
        }

    @staticmethod
    def _key_public(target: _Target) -> dict[str, Any]:
        meta = describe_secret_ref(target.api_key_ref)
        return {
            "source": target.key_source,
            "present": bool(target.api_key),
            "env": str(meta.get("env") or target.key_env or ""),
            "ref": target.api_key_ref,
            "stored": target.key_stored,
            "managed": bool(meta.get("managed")),
        }

    def _copy_text(self, template: str, target: _Target, detail: str) -> str:
        text = template.replace("{provider}", target.provider or "the provider")
        text = text.replace(
            "{model}", target.model_id or "the selected model"
        )
        text = text.replace("{detail}", detail)
        return self._scrub(text, target)

    @staticmethod
    def _scrub(value: str, target: _Target) -> str:
        text = value or ""
        for secret in (target.api_key,):
            if secret:
                text = text.replace(secret, "***")
        return text

    def _missing_key_detail(self, target: _Target) -> str:
        if target.key_env:
            return (
                f"Environment variable {target.key_env} is not set in the API host. "
                "Set it and retry, or paste a key for this test."
            )
        ref = target.api_key_ref or "the stored key reference"
        return (
            f"{ref} resolves to no value in this API process. Update the source or "
            "rotate the endpoint key, then retry."
        )

    # -- key files / audit ------------------------------------------------

    def _remove_managed_key(self, ref: str) -> bool:
        if not ref.startswith("secret-file://"):
            return False
        relative = ref[len("secret-file://") :]
        if not relative.startswith(ENDPOINT_KEY_DIR + "/"):
            return False
        try:
            path = resolve_secret_file(relative, home=self.settings.home)
            path.unlink()
            return True
        except (SecretError, OSError):
            return False

    def _audit(
        self,
        action: str,
        endpoint: ModelEndpoint,
        *,
        changed: bool,
        key_source: str,
        reason: str,
        actor: str,
    ) -> dict[str, Any]:
        record = {
            "ts": time.time(),
            "action": action,
            "actor": actor or "local",
            "endpoint_id": endpoint.endpoint_id,
            "provider": endpoint.provider,
            "key_source": key_source,
            "api_key_ref": endpoint.api_key_ref,
            "changed": bool(changed),
            "reason": (reason or "")[:200],
        }
        path = Path(self.settings.home) / KEY_AUDIT_FILE
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if os.name == "posix":
                try:
                    os.chmod(path.parent, 0o700)
                except OSError:
                    pass
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, sort_keys=True) + "\n")
        except OSError:
            pass
        return record


__all__ = [
    "ENDPOINT_KEY_DIR",
    "KEY_AUDIT_FILE",
    "ConnectionInput",
    "ProviderCheckService",
    "validate_base_url",
    "validate_model_id",
    "validate_raw_key",
]
