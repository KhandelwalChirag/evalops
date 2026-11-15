"""Benchy gateway: the run budget must not become the model's output request.

A run-wide completion budget (for example 2,000,000 tokens) is a total across
every call. Sending it as `max_tokens` asks a provider for an impossible single
completion and is rejected with HTTP 400/402 before any model work happens.
These tests pin the per-call clamp.
"""

from __future__ import annotations

import json
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from benchy.domain import ModelRef
from benchy.gateway import Gateway, GatewayConfig


class _Capture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.bodies.append(body)
        payload = json.dumps(
            {
                "id": "chatcmpl-test",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1},
            }
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    server.bodies = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _gateway(upstream, tmp_path, **config):
    model = ModelRef(endpoint_id="mep_test", model_id="test-model", price_known=True)
    return Gateway(
        GatewayConfig(
            run_id="run_test",
            trial_id="trial_test",
            model=model,
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            log_path=tmp_path / "gateway.jsonl",
            **config,
        )
    )


def _post(url: str, payload: dict) -> int:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        response.read()
        return response.status


def test_missing_max_tokens_gets_per_call_ceiling_not_run_budget(tmp_path, upstream):
    gateway = _gateway(
        upstream,
        tmp_path,
        max_completion_tokens=2_000_000,
        max_tokens_per_call=32_768,
    )
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(url, {"model": "test-model", "messages": [{"role": "user", "content": "hi"}]}) == 200
    finally:
        gateway.stop()
    assert upstream.bodies[0]["max_tokens"] == 32_768


def test_client_max_tokens_below_cap_is_preserved(tmp_path, upstream):
    gateway = _gateway(upstream, tmp_path, max_completion_tokens=2_000_000)
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(url, {"model": "test-model", "messages": [], "max_tokens": 1000}) == 200
    finally:
        gateway.stop()
    assert upstream.bodies[0]["max_tokens"] == 1000


def test_remaining_budget_smaller_than_cap_wins(tmp_path, upstream):
    gateway = _gateway(
        upstream,
        tmp_path,
        max_completion_tokens=500,
        max_tokens_per_call=32_768,
    )
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(url, {"model": "test-model", "messages": [], "max_tokens": 128_000}) == 200
    finally:
        gateway.stop()
    assert upstream.bodies[0]["max_tokens"] == 500
