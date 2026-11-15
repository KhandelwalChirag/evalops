"""OSS-016: provider/key validation UX (deterministic transport).

Every test uses an injected transport and the simulated runtime. Nothing calls
a real provider. The regression tests exercise the security invariant: a raw
key may exist only in memory or in the managed ``0600`` secret file, never in
an API response, the SQLite database, an audit line, or a log record.
"""

from __future__ import annotations

import json
import logging
import stat
from pathlib import Path

import pytest

from benchy.domain import ModelEndpoint, ModelInfo
from benchy.errors import SecretError, ValidationError
from benchy.model_preflight import ModelPreflight, TransportResponse
from benchy.provider_check import ProviderCheckService, validate_base_url
from benchy.secrets import write_secret_file

PASTED = "sk-pasted-" + "V" * 32
ENV_SECRET = "sk-env-" + "E" * 32


class ScriptedTransport:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def request(self, method, url, *, headers=None, body=None, timeout=15.0, stream=False):
        payload = json.loads(body.decode()) if body else {}
        call = {
            "method": method,
            "url": url,
            "headers": dict(headers or {}),
            "body": payload,
            "timeout": timeout,
            "stream": stream,
        }
        self.calls.append(call)
        return self.handler(call)


def _json_response(status=200, payload=None, *, first_byte_s=0.02, elapsed_s=0.05):
    return TransportResponse(
        status=status,
        body=json.dumps(payload or {}).encode(),
        first_byte_s=first_byte_s,
        elapsed_s=elapsed_s,
    )


def _catalog(*models):
    return _json_response(
        200,
        {"object": "list", "data": [{"id": model, "object": "model"} for model in models]},
    )


def _chat_ok():
    return _json_response(
        200,
        {
            "id": "chatcmpl-test",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "OK"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2},
        },
    )


def _happy(call):
    if call["method"] == "GET" and call["url"].endswith("/models"):
        return _catalog("vendor/model")
    if call["method"] == "POST" and call["url"].endswith("/chat/completions"):
        return _chat_ok()
    raise AssertionError(f"unexpected call {call}")


def _service(context, handler=_happy):
    return ProviderCheckService(context, transport=ScriptedTransport(handler))


def _endpoint(
    context,
    *,
    endpoint_id="mep_key_test",
    provider="openai-compatible",
    base_url="https://provider.test/v1",
    api_key_ref="",
    model_id="vendor/model",
):
    endpoint = ModelEndpoint(
        endpoint_id=endpoint_id,
        project_id=context.project.project_id,
        provider=provider,
        base_url=base_url,
        api_key_ref=api_key_ref,
        label="key test",
        models=[ModelInfo(model_id=model_id, label=model_id)],
    )
    context.store.save_endpoint(endpoint)
    return endpoint


def _transient(**overrides):
    body = {
        "provider": "openai-compatible",
        "model_id": "vendor/model",
        "base_url": "https://provider.test/v1",
        "api_key": PASTED,
    }
    body.update(overrides)
    return body


# ---------------------------------------------------------------------------
# Test connection: success and key sources
# ---------------------------------------------------------------------------


def test_connection_passes_with_catalog_and_minimal_chat_only(context):
    service = _service(context)
    result = service.test_connection(_transient())

    assert result["ok"] is True
    assert result["verdict"] in {"pass", "warn"}
    assert result["status"] == "connected"
    assert result["failure_class"] == ""
    assert [check["name"] for check in result["checks"]] == ["catalog", "chat", "latency"]
    by_name = {check["name"]: check for check in result["checks"]}
    assert by_name["catalog"]["status"] == "pass"
    assert by_name["chat"]["status"] == "pass"
    assert by_name["latency"]["status"] == "skipped"
    assert result["latency"]["measured"] is False
    assert result["key"] == {
        "source": "pasted",
        "present": True,
        "env": "",
        "ref": "",
        "stored": False,
        "managed": False,
    }
    assert PASTED not in json.dumps(result)
    # Exactly the catalog + one minimal chat call; no latency probe.
    assert [call["method"] for call in service.transport.calls] == ["GET", "POST"]
    assert service.transport.calls[0]["url"] == "https://provider.test/v1/models"
    assert service.transport.calls[1]["url"] == "https://provider.test/v1/chat/completions"
    assert service.transport.calls[1]["body"]["max_tokens"] == 8
    assert service.transport.calls[1]["headers"]["Authorization"] == f"Bearer {PASTED}"


def test_connection_existing_endpoint_uses_stored_env_key(context, monkeypatch):
    monkeypatch.setenv("BENCHY_PROVIDER_TEST_KEY", ENV_SECRET)
    endpoint = _endpoint(context, api_key_ref="env://BENCHY_PROVIDER_TEST_KEY")
    service = _service(context)
    result = service.test_connection(
        {"endpoint_id": endpoint.endpoint_id, "model_id": "vendor/model"}
    )

    assert result["ok"] is True
    assert result["endpoint_id"] == endpoint.endpoint_id
    assert result["model_ref"] == f"{endpoint.endpoint_id}::vendor/model"
    assert result["key"]["source"] == "env"
    assert result["key"]["present"] is True
    assert result["key"]["ref"] == "env://BENCHY_PROVIDER_TEST_KEY"
    assert result["key"]["stored"] is True
    assert service.transport.calls[0]["headers"]["Authorization"] == f"Bearer {ENV_SECRET}"
    assert ENV_SECRET not in json.dumps(result)


def test_connection_env_var_wins_over_pasted_key(context, monkeypatch):
    monkeypatch.setenv("BENCHY_PROVIDER_TEST_KEY", ENV_SECRET)
    service = _service(
        context,
        lambda call: _catalog("vendor/model")
        if call["method"] == "GET"
        else _chat_ok(),
    )
    result = service.test_connection(
        _transient(api_key_env="BENCHY_PROVIDER_TEST_KEY", api_key=PASTED)
    )

    assert result["ok"] is True
    assert result["key"]["source"] == "env"
    assert result["key"]["ref"] == "env://BENCHY_PROVIDER_TEST_KEY"
    assert any("takes precedence" in warning for warning in result["warnings"])
    assert service.transport.calls[0]["headers"]["Authorization"] == f"Bearer {ENV_SECRET}"
    serialized = json.dumps(result)
    assert PASTED not in serialized
    assert ENV_SECRET not in serialized


def test_connection_probes_keyless_endpoint_honestly(context):
    service = _service(context)
    result = service.test_connection(_transient(api_key=""))

    assert result["ok"] is True
    assert result["key"]["source"] == "none"
    assert result["key"]["present"] is False
    assert any("without authorization" in warning for warning in result["warnings"])
    assert "Authorization" not in service.transport.calls[0]["headers"]


def test_connection_fixture_provider_needs_no_network(context):
    transport = ScriptedTransport(
        lambda call: (_ for _ in ()).throw(AssertionError("no HTTP for the fixture"))
    )
    service = ProviderCheckService(context, transport=transport)
    result = service.test_connection(
        {"provider": "benchy-fake", "model_id": "fixture-model", "base_url": "fake://benchy"}
    )

    assert result["ok"] is True
    assert result["failure_class"] == ""
    assert transport.calls == []
    assert result["key"]["source"] == "none"


# ---------------------------------------------------------------------------
# Test connection: shape validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "overrides",
    [
        {"provider": "not-a-provider"},
        {"base_url": "ftp://provider.test/v1"},
        {"base_url": "https://user:pass@provider.test/v1"},
        {"base_url": "https://provider.test/v1?key=leak"},
        {"provider": "openai-compatible", "base_url": "fake://benchy"},
        {"provider": "openai-compatible", "model_id": ""},
        {"provider": "openai-compatible", "model_id": "vendor/model with space"},
    ],
)
def test_connection_shape_errors_never_make_a_network_call(context, overrides):
    transport = ScriptedTransport(
        lambda call: (_ for _ in ()).throw(AssertionError("shape errors must not probe"))
    )
    service = ProviderCheckService(context, transport=transport)
    result = service.test_connection(_transient(**overrides))

    assert result["ok"] is False
    assert result["verdict"] == "fail"
    assert result["failure_class"] == "config_error"
    assert result["disabled_reasons"]
    assert result["action"]
    assert transport.calls == []
    assert PASTED not in json.dumps(result)


def test_connection_endpoint_combination_must_match(context):
    endpoint = _endpoint(context, api_key_ref="env://BENCHY_PROVIDER_TEST_KEY")
    service = _service(context)

    provider_mismatch = service.test_connection(
        {
            "endpoint_id": endpoint.endpoint_id,
            "provider": "openrouter",
            "model_id": "vendor/model",
        }
    )
    assert provider_mismatch["failure_class"] == "config_error"
    assert "provider" in provider_mismatch["fields"]

    base_mismatch = service.test_connection(
        {
            "endpoint_id": endpoint.endpoint_id,
            "base_url": "https://other.test/v1",
            "model_id": "vendor/model",
        }
    )
    assert base_mismatch["failure_class"] == "config_error"
    assert "base_url" in base_mismatch["fields"]

    model_mismatch = service.test_connection(
        {"endpoint_id": endpoint.endpoint_id, "model_id": "vendor/other"}
    )
    assert model_mismatch["failure_class"] == "config_error"
    assert "model_id" in model_mismatch["fields"]
    assert service.transport.calls == []


def test_connection_unset_env_is_missing_key_without_network(context, monkeypatch):
    monkeypatch.delenv("BENCHY_UNSET_PROVIDER_KEY", raising=False)
    transport = ScriptedTransport(
        lambda call: (_ for _ in ()).throw(AssertionError("missing key must not probe"))
    )
    service = ProviderCheckService(context, transport=transport)
    result = service.test_connection(
        _transient(api_key="", api_key_env="BENCHY_UNSET_PROVIDER_KEY")
    )

    assert result["ok"] is False
    assert result["failure_class"] == "missing_key"
    assert "BENCHY_UNSET_PROVIDER_KEY" in result["detail"]
    assert result["key"]["present"] is False
    assert transport.calls == []


def test_validate_base_url_normalizes_and_rejects_unsafe_forms():
    assert validate_base_url(" https://provider.test/v1/ ", provider="openrouter") == (
        "https://provider.test/v1"
    )
    assert validate_base_url("fake://benchy/", provider="benchy-fake") == "fake://benchy"
    for value in (
        "http://",
        "https://user@provider.test/v1",
        "https://provider.test/v1#fragment",
        "file:///tmp/key",
    ):
        with pytest.raises(ValidationError):
            validate_base_url(value, provider="openai-compatible")


# ---------------------------------------------------------------------------
# Test connection: classified provider failures
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "status, failure_class",
    [(401, "unauthorized"), (403, "forbidden")],
)
def test_connection_catalog_entitlement_failures(context, status, failure_class):
    service = _service(
        context,
        lambda call: _json_response(status, {"error": {"message": "denied"}}),
    )
    result = service.test_connection(_transient())

    assert result["ok"] is False
    assert result["failure_class"] == failure_class
    assert result["http_status"] == status
    assert result["action"]
    # The same credential would fail chat too; do not spend another call.
    assert len(service.transport.calls) == 1


def test_connection_404_is_classified_and_actionable(context):
    service = _service(
        context,
        lambda call: _json_response(404, {"error": {"message": "missing"}}),
    )
    result = service.test_connection(_transient())

    assert result["ok"] is False
    assert result["failure_class"] == "not_found"
    assert result["http_status"] == 404
    assert "base URL" in result["action"]
    assert len(service.transport.calls) == 2


@pytest.mark.parametrize(
    "exception, failure_class, retryable",
    [
        (TimeoutError("upstream timed out"), "timeout", True),
        (ConnectionRefusedError("connection refused"), "unreachable", True),
    ],
)
def test_connection_timeout_and_unreachable_are_not_auth_failures(
    context, exception, failure_class, retryable
):
    def handler(call):
        raise exception

    service = _service(context, handler)
    result = service.test_connection(_transient())

    assert result["ok"] is False
    assert result["failure_class"] == failure_class
    assert result["retryable"] is retryable
    assert result["http_status"] is None
    assert "retry" in result["action"].lower()


def test_connection_model_not_listed_even_when_chat_answers(context):
    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/other-model")
        return _chat_ok()

    service = _service(context, handler)
    result = service.test_connection(_transient())

    assert result["ok"] is False
    assert result["failure_class"] == "model_not_listed"
    assert "vendor/model" in result["action"]
    assert result["entitlement"]["catalog_ok"] is True
    assert result["entitlement"]["chat_ok"] is True


def test_connection_chat_401_is_unauthorized(context):
    def handler(call):
        if call["method"] == "GET":
            return _catalog("vendor/model")
        return _json_response(401, {"error": {"message": "bad key"}})

    service = _service(context, handler)
    result = service.test_connection(_transient())
    assert result["failure_class"] == "unauthorized"
    assert result["http_status"] == 401


def test_probe_connection_does_not_persist_preflight_metadata(context):
    endpoint = _endpoint(context, api_key_ref="")
    preflight = ModelPreflight(
        context.settings, context.store, transport=ScriptedTransport(_happy)
    )
    from benchy.domain import ModelRef

    result = preflight.probe_connection(
        ModelRef(
            endpoint_id=endpoint.endpoint_id,
            model_id="vendor/model",
            provider=endpoint.provider,
            base_url=endpoint.base_url,
        )
    )
    assert result.verdict == "pass"
    assert context.store.get_endpoint(endpoint.endpoint_id).rate_limits.get("preflight") is None


# ---------------------------------------------------------------------------
# Key rotation / deletion
# ---------------------------------------------------------------------------


def test_rotate_stores_pasted_key_in_0600_secret_file_and_audits(context):
    endpoint = _endpoint(context)
    service = _service(context)
    response = service.rotate_key(endpoint.endpoint_id, api_key=PASTED, reason="test rotate")

    relative = f"secrets/endpoints/{endpoint.endpoint_id}.key"
    path = Path(context.settings.home) / relative
    assert response["changed"] is True
    assert response["key_present"] is True
    assert response["key_source"] == "secret-file"
    assert response["managed"] is True
    assert response["api_key_ref"] == f"secret-file://{relative}"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert path.read_text(encoding="utf-8") == PASTED
    assert PASTED not in json.dumps(response)

    stored = context.store.get_endpoint(endpoint.endpoint_id)
    assert stored.api_key_ref == f"secret-file://{relative}"
    assert PASTED not in json.dumps(stored.to_dict())

    audit = Path(context.settings.home) / "audit" / "keys.jsonl"
    lines = [json.loads(line) for line in audit.read_text(encoding="utf-8").splitlines()]
    assert lines[-1]["action"] == "key.create"
    assert lines[-1]["key_source"] == "secret-file"
    assert PASTED not in audit.read_text(encoding="utf-8")

    again = service.rotate_key(endpoint.endpoint_id, api_key=PASTED)
    assert again["changed"] is False
    assert again["api_key_ref"] == response["api_key_ref"]


def test_rotate_env_is_idempotent_and_delete_is_safe(context, monkeypatch):
    monkeypatch.setenv("BENCHY_ROTATE_KEY", ENV_SECRET)
    endpoint = _endpoint(context, provider="openai-compatible")
    service = _service(context)

    first = service.rotate_key(endpoint.endpoint_id, api_key_env="BENCHY_ROTATE_KEY")
    assert first["changed"] is True
    assert first["key_source"] == "env"
    assert first["key_present"] is True
    assert first["api_key_ref"] == "env://BENCHY_ROTATE_KEY"

    second = service.rotate_key(endpoint.endpoint_id, api_key_env="BENCHY_ROTATE_KEY")
    assert second["changed"] is False

    deleted = service.delete_key(endpoint.endpoint_id, reason="test delete")
    assert deleted["deleted"] is True
    assert deleted["changed"] is True
    assert deleted["key_present"] is False
    assert deleted["api_key_ref"] == ""
    assert context.store.get_endpoint(endpoint.endpoint_id).api_key_ref == ""

    absent = service.delete_key(endpoint.endpoint_id)
    assert absent["deleted"] is False
    assert absent["already_absent"] is True
    assert absent["changed"] is False

    audit = Path(context.settings.home) / "audit" / "keys.jsonl"
    text = audit.read_text(encoding="utf-8")
    assert "key.delete" in text
    assert ENV_SECRET not in text


def test_rotate_pasted_replacement_removes_the_previous_managed_file(context):
    endpoint = _endpoint(context)
    old_relative = "secrets/endpoints/old-endpoint.key"
    old_path = write_secret_file(old_relative, "sk-old-" + "O" * 30, home=context.settings.home)
    payload = endpoint.to_dict()
    payload["api_key_ref"] = f"secret-file://{old_relative}"
    context.store.save_endpoint(type(endpoint).from_dict(payload))

    service = _service(context)
    response = service.rotate_key(endpoint.endpoint_id, api_key=PASTED)

    assert response["file_removed"] is True
    assert not old_path.exists()
    assert (Path(context.settings.home) / "secrets/endpoints" / f"{endpoint.endpoint_id}.key").exists()


def test_rotate_and_delete_reject_ambiguous_or_raw_references(context):
    endpoint = _endpoint(context)
    service = _service(context)

    with pytest.raises(ValidationError):
        service.rotate_key(
            endpoint.endpoint_id, api_key=PASTED, api_key_env="BENCHY_ROTATE_KEY"
        )
    with pytest.raises(ValidationError):
        service.rotate_key(endpoint.endpoint_id, api_key="")
    with pytest.raises(SecretError):
        service.rotate_key(
            endpoint.endpoint_id,
            api_key_ref="sk-" + "R" * 40,
        )
    assert context.store.get_endpoint(endpoint.endpoint_id).api_key_ref == ""


def test_delete_leaves_an_external_secret_file_in_place(context):
    external = write_secret_file(
        "secrets/setup/external.key", "sk-external-" + "X" * 30, home=context.settings.home
    )
    endpoint = _endpoint(
        context, api_key_ref="secret-file://secrets/setup/external.key"
    )
    service = _service(context)
    response = service.delete_key(endpoint.endpoint_id)

    assert response["deleted"] is True
    assert response["file_removed"] is False
    assert external.exists()
    assert any("left in place" in warning for warning in response["warnings"])


# ---------------------------------------------------------------------------
# API lifecycle and no-echo regression
# ---------------------------------------------------------------------------


def _api_endpoint(api_client, model_id="vendor/model"):
    response = api_client.post(
        "/api/v1/endpoints",
        json={
            "provider": "openai-compatible",
            "base_url": "https://provider.test/v1",
            "label": "api key test",
            "api_key_env": "BENCHY_API_KEY_TEST",
            "model_id": model_id,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_api_test_connection_classifies_401_without_echo(api_client, context):
    context.preflight.transport = ScriptedTransport(
        lambda call: _json_response(401, {"error": {"message": "denied"}})
    )
    response = api_client.post(
        "/api/v1/setup/provider:test-connection",
        json={
            "provider": "openai-compatible",
            "model_id": "vendor/model",
            "base_url": "https://provider.test/v1",
            "api_key": PASTED,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["failure_class"] == "unauthorized"
    assert payload["http_status"] == 401
    assert payload["key"]["source"] == "pasted"
    assert PASTED not in response.text

    alias = api_client.post(
        "/api/v1/models:test-connection",
        json={
            "provider": "openai-compatible",
            "model_id": "vendor/model",
            "base_url": "https://provider.test/v1",
            "api_key": PASTED,
        },
    )
    assert alias.status_code == 200
    assert alias.json()["failure_class"] == "unauthorized"


def test_api_test_connection_existing_endpoint_and_env(api_client, context, monkeypatch):
    monkeypatch.setenv("BENCHY_API_KEY_TEST", ENV_SECRET)
    endpoint = _api_endpoint(api_client)
    context.preflight.transport = ScriptedTransport(_happy)

    response = api_client.post(
        "/api/v1/setup/provider:test-connection",
        json={"endpoint_id": endpoint["endpoint_id"], "model_id": "vendor/model"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is True
    assert payload["key"]["source"] == "env"
    assert payload["key"]["ref"] == "env://BENCHY_API_KEY_TEST"
    assert ENV_SECRET not in response.text


@pytest.mark.parametrize(
    "kind, failure_class, http_status",
    [
        ("401", "unauthorized", 401),
        ("403", "forbidden", 403),
        ("404", "not_found", 404),
        ("timeout", "timeout", None),
        ("unreachable", "unreachable", None),
    ],
)
def test_api_classifies_every_connection_failure(
    api_client, context, kind, failure_class, http_status
):
    def handler(call):
        if kind == "timeout":
            raise TimeoutError("upstream timed out")
        if kind == "unreachable":
            raise ConnectionRefusedError("connection refused")
        return _json_response(int(kind), {"error": {"message": kind}})

    context.preflight.transport = ScriptedTransport(handler)
    response = api_client.post(
        "/api/v1/setup/provider:test-connection",
        json={
            "provider": "openai-compatible",
            "model_id": "vendor/model",
            "base_url": "https://provider.test/v1",
            "api_key": PASTED,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["ok"] is False
    assert payload["failure_class"] == failure_class
    assert payload["http_status"] == http_status
    assert payload["action"]
    assert PASTED not in response.text


def test_api_rotate_status_and_delete_lifecycle(api_client, context):
    endpoint = _api_endpoint(api_client)
    endpoint_id = endpoint["endpoint_id"]

    rotated = api_client.post(
        f"/api/v1/endpoints/{endpoint_id}:rotate-key",
        json={"api_key": PASTED, "reason": "api rotate"},
        headers={"Idempotency-Key": "rotate-1"},
    )
    assert rotated.status_code == 200, rotated.text
    payload = rotated.json()
    assert payload["changed"] is True
    assert payload["key_present"] is True
    assert payload["api_key_ref"] == f"secret-file://secrets/endpoints/{endpoint_id}.key"
    assert PASTED not in rotated.text

    status = api_client.get(f"/api/v1/endpoints/{endpoint_id}/key")
    assert status.status_code == 200
    assert status.json()["key_present"] is True
    assert status.json()["managed"] is True
    assert PASTED not in status.text

    replay = api_client.post(
        f"/api/v1/endpoints/{endpoint_id}:rotate-key",
        json={"api_key": PASTED, "reason": "api rotate"},
        headers={"Idempotency-Key": "rotate-1"},
    )
    assert replay.status_code == 200
    assert replay.json() == payload

    deleted = api_client.delete(
        f"/api/v1/endpoints/{endpoint_id}/key",
        params={"reason": "api delete"},
        headers={"Idempotency-Key": "delete-1"},
    )
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert deleted.json()["file_removed"] is True

    absent = api_client.delete(
        f"/api/v1/endpoints/{endpoint_id}/key",
        params={"reason": "api delete again"},
    )
    assert absent.status_code == 200
    assert absent.json()["already_absent"] is True
    assert api_client.get(f"/api/v1/endpoints/{endpoint_id}/key").json()["key_present"] is False


def test_api_rotate_rejects_raw_reference_without_echo(api_client):
    endpoint = _api_endpoint(api_client)
    raw = "sk-" + "Q" * 40
    response = api_client.post(
        f"/api/v1/endpoints/{endpoint['endpoint_id']}:rotate-key",
        json={"api_key_ref": raw},
    )
    assert response.status_code == 400
    assert raw not in response.text
    assert api_client.get(f"/api/v1/endpoints/{endpoint['endpoint_id']}/key").json()[
        "key_present"
    ] is False


def test_api_endpoint_and_options_report_key_source_without_value(api_client, context):
    endpoint = _api_endpoint(api_client)
    context.provider_check().rotate_key(endpoint["endpoint_id"], api_key=PASTED)

    options = api_client.get("/api/v1/setup/options")
    assert options.status_code == 200
    payload = options.json()
    provider = next(p for p in payload["providers"] if p["id"] == "openai-compatible")
    assert provider["key_present"] is True
    assert provider["key_source"] == "secret-file"
    assert PASTED not in options.text

    listed = api_client.get("/api/v1/endpoints")
    assert listed.status_code == 200
    assert PASTED not in listed.text
    status = api_client.get(f"/api/v1/endpoints/{endpoint['endpoint_id']}/key")
    assert status.json()["key_source"] == "secret-file"


def test_no_secret_in_responses_database_audit_or_logs(api_client, context, caplog):
    caplog.set_level(logging.DEBUG)
    endpoint = _api_endpoint(api_client)
    rotated = api_client.post(
        f"/api/v1/endpoints/{endpoint['endpoint_id']}:rotate-key",
        json={"api_key": PASTED, "reason": "security regression"},
    )
    assert rotated.status_code == 200

    responses = [
        api_client.get("/api/v1/endpoints"),
        api_client.get("/api/v1/models"),
        api_client.get("/api/v1/setup/options"),
        api_client.get(f"/api/v1/endpoints/{endpoint['endpoint_id']}/key"),
    ]
    for response in responses:
        assert response.status_code == 200
        assert PASTED not in response.text, response.request.url

    home = Path(context.settings.home)
    for path in home.rglob("*"):
        if not path.is_file():
            continue
        if path == home / "secrets/endpoints" / f"{endpoint['endpoint_id']}.key":
            assert path.read_text(encoding="utf-8") == PASTED
            continue
        data = path.read_bytes()
        assert PASTED.encode() not in data, f"secret leaked into {path}"
    assert PASTED not in caplog.text


# ---------------------------------------------------------------------------
# Web wiring
# ---------------------------------------------------------------------------


def test_ui_has_test_connection_rotate_and_delete_controls():
    js = (
        Path(__file__).resolve().parents[2] / "benchy" / "web" / "assets" / "app.js"
    ).read_text(encoding="utf-8")

    assert "Test connection" in js
    assert "data-setup-test" in js
    assert '"/setup/provider:test-connection"' in js
    assert "setupTestDisabledReason" in js
    assert "data-setup-rotate-key" in js
    assert "data-setup-delete-key" in js
    assert "data-test-endpoint" in js
    assert "data-delete-key" in js
    assert ":rotate-key" in js
    assert "/key?" in js
    # The value is never interpolated into the DOM; only presence/source is.
    for bad in (
        "esc(f.apiKey)",
        "esc(s.form.apiKey)",
        'value="${f.apiKey}"',
        'value="${s.form.apiKey}"',
    ):
        assert bad not in js
    assert "r.action" in js
    assert "r.failure_class" in js
    assert "key_present" in js
