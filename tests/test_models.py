"""Model catalog: live provider inventory, classification, and probes."""

from __future__ import annotations

import json

from evalops.models import (
    PROVIDERS,
    agent_ready,
    classify,
    fetch_catalog,
    probe_model,
    provider_preset,
)


def _fake_server_payload(model_ids):
    return {"object": "list", "data": [{"id": m, "object": "model"} for m in model_ids]}


def test_classification_separates_agents_from_the_rest():
    assert "chat" in classify("nvidia/nemotron-3-super-120b-a12b")
    assert "coder" in classify("deepseek-ai/deepseek-coder-6.7b-instruct")
    assert "coder" in classify("mistralai/codestral-22b-instruct-v0.1")
    assert "fast" in classify("nvidia/nemotron-nano-3-30b-a3b")

    # guards, embeddings, parsers and reward models are not agents
    for not_agent in (
        "nvidia/llama-3.1-nemoguard-8b-content-safety",
        "nvidia/nemotron-3-embed-1b",
        "nvidia/nemotron-parse-2.0",
        "nvidia/nemotron-4-340b-reward",
    ):
        assert "chat" not in classify(not_agent), not_agent
        assert "non-chat" in classify(not_agent), not_agent


def test_agent_ready_filters_to_chat_models():
    models = [
        type("M", (), {"model_id": "a", "agent_ready": True, "tags": ["chat"]})(),
        type("M", (), {"model_id": "b", "agent_ready": False, "tags": ["non-chat"]})(),
    ]
    assert [m.model_id for m in agent_ready(models)] == ["a"]


def test_fetch_catalog_reads_the_provider(monkeypatch):
    import urllib.request

    class _Response:
        def __init__(self, payload):
            self._payload = payload

        def read(self):
            return json.dumps(self._payload).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *a, **k: _Response(_fake_server_payload(["x/y-instruct"]))
    )
    catalog = fetch_catalog("https://example.test/v1", "key")
    assert [m.model_id for m in catalog] == ["x/y-instruct"]
    assert "chat" in catalog[0].tags


def test_fetch_catalog_never_raises():
    """A provider being down must not take the CLI down with it."""
    import urllib.request

    def _boom(*args, **kwargs):
        raise OSError("unreachable")

    original = urllib.request.urlopen
    urllib.request.urlopen = _boom
    try:
        assert fetch_catalog("https://example.test/v1", "key") == []
    finally:
        urllib.request.urlopen = original


def test_probe_reports_a_live_model(monkeypatch):
    import urllib.request

    class _Response:
        def read(self):
            return json.dumps(
                {"choices": [{"message": {"content": "OK"}}], "usage": {"completion_tokens": 2}}
            ).encode()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: _Response())
    info = probe_model("https://example.test/v1", "key", "vendor/model-instruct")
    assert info.live is True
    assert info.detail


def test_probe_records_a_failure_instead_of_raising(monkeypatch):
    import urllib.error
    import urllib.request

    def _boom(*args, **kwargs):
        raise urllib.error.HTTPError("u", 429, "Too Many Requests", {}, None)

    monkeypatch.setattr(urllib.request, "urlopen", _boom)
    info = probe_model("https://example.test/v1", "key", "vendor/model-instruct")
    assert info.live is False
    assert "429" in info.detail


def test_provider_presets_are_known():
    assert "nvidia-nim" in PROVIDERS
    assert provider_preset("nvidia-nim")["base_url"].startswith("https://")
    try:
        provider_preset("nope")
    except KeyError as exc:
        assert "unknown provider" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("unknown provider must raise")
