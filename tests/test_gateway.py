"""Gateway proxy: relay fidelity, usage capture, cost accounting, error paths."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from evalops.gateway.base import read_costs
from evalops.gateway.proxy import GatewayConfig, GatewayProxy


class _UpstreamHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.server.last_auth = self.headers.get("Authorization")
        if getattr(self.server, "streaming", False):
            sse = (
                'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                'data: {"choices":[{"delta":{}}],"usage":{"prompt_tokens":100,"completion_tokens":50}}\n\n'
                "data: [DONE]\n\n"
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(sse)))
            self.end_headers()
            self.wfile.write(sse)
        else:
            payload = json.dumps(
                {
                    "choices": [{"message": {"content": "hello"}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                }
            ).encode()
            headers = {}
            if getattr(self.server, "gzip", False):
                import gzip as _gzip

                payload = _gzip.compress(payload)
                headers["Content-Encoding"] = "gzip"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(payload)


@pytest.fixture()
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _UpstreamHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _post(url: str, payload: dict) -> tuple[int, bytes]:
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.status, response.read()


def test_non_streaming_relay_and_cost(tmp_path, upstream):
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        status, body = _post(url, {"model": "fake-model", "messages": []})
    finally:
        proxy.stop()

    assert status == 200
    assert json.loads(body)["choices"][0]["message"]["content"] == "hello"

    costs = read_costs(tmp_path / "gateway.jsonl")
    assert costs["calls"] == 1
    # fake-model pricing: $1/M in, $2/M out => 1000 in + 500 out = $0.002
    assert costs["total_usd"] == pytest.approx(0.002)
    assert costs["unknown_price_calls"] == 0


def test_streaming_relay_captures_usage(tmp_path, upstream):
    upstream.streaming = True
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        status, body = _post(url, {"model": "fake-model", "messages": [], "stream": True})
    finally:
        proxy.stop()

    assert status == 200
    assert b"data:" in body and b"[DONE]" in body
    costs = read_costs(tmp_path / "gateway.jsonl")
    assert costs["prompt_tokens"] == 100
    assert costs["completion_tokens"] == 50
    # 100 in @ $1/M + 50 out @ $2/M = $0.0002
    assert costs["total_usd"] == pytest.approx(0.0002)


def test_unknown_model_is_flagged_not_silently_zero(tmp_path, upstream):
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        _post(url, {"model": "mystery-model-9000", "messages": []})
    finally:
        proxy.stop()

    costs = read_costs(tmp_path / "gateway.jsonl")
    assert costs["unknown_price_calls"] == 1
    assert costs["total_usd"] == 0.0  # zero, but *flagged*


def test_upstream_unreachable_maps_to_502(tmp_path):
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url="http://127.0.0.1:9",  # discard port: nothing listens
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        with pytest.raises(urllib.error.HTTPError) as excinfo:
            _post(url, {"model": "fake-model", "messages": []})
    finally:
        proxy.stop()

    assert excinfo.value.code == 502
    costs = read_costs(tmp_path / "gateway.jsonl")
    assert costs["calls"] == 1


def test_gateway_owns_upstream_credentials(tmp_path, upstream):
    """A harness ships a placeholder key; the gateway must swap in the real one.

    Relaying the placeholder would 401 upstream, and relaying the real key would
    spread it further than necessary. Only the gateway's own value may be sent.
    """
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
            api_key="sk-real-upstream",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps({"model": "fake-model", "messages": []}).encode(),
            headers={"Content-Type": "application/json", "Authorization": "Bearer evalops-gateway"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            response.read()
    finally:
        proxy.stop()

    assert upstream.last_auth == "Bearer sk-real-upstream"


def test_gateway_adds_auth_when_harness_sends_none(tmp_path, upstream):
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
            api_key="sk-real-upstream",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        _post(url, {"model": "fake-model", "messages": []})
    finally:
        proxy.stop()

    assert upstream.last_auth == "Bearer sk-real-upstream"


def test_gateway_without_key_does_not_invent_auth(tmp_path, upstream):
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        _post(url, {"model": "fake-model", "messages": []})
    finally:
        proxy.stop()

    assert upstream.last_auth is None


def test_gzip_response_is_logged_and_relayed_intact(tmp_path, upstream):
    """Providers gzip when the client advertises it; usage must still be read.

    A parse failure here used to raise inside the relay thread, resetting the
    harness connection mid-trial.
    """
    upstream.gzip = True
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            run_id="r1",
            trial_id="t1",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    url = proxy.start() + "/chat/completions"
    try:
        request = urllib.request.Request(
            url,
            data=json.dumps({"model": "fake-model", "messages": []}).encode(),
            headers={"Content-Type": "application/json", "Accept-Encoding": "gzip"},
            method="POST",
        )
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
    finally:
        proxy.stop()

    import gzip as _gzip

    assert json.loads(_gzip.decompress(raw))["choices"][0]["message"]["content"] == "hello"
    costs = read_costs(tmp_path / "gateway.jsonl")
    assert costs["calls"] == 1
    assert costs["prompt_tokens"] == 1000


def test_target_url_avoids_duplicate_v1():
    proxy = GatewayProxy(
        GatewayConfig(
            upstream_base_url="https://openrouter.ai/api/v1",
            run_id="r", trial_id="t", log_path="/tmp/never.jsonl",
        )
    )
    assert proxy.target_url("/v1/chat/completions") == "https://openrouter.ai/api/v1/chat/completions"
    assert proxy.target_url("/chat/completions") == "https://openrouter.ai/api/v1/chat/completions"
