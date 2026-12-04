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

from benchy.costing import CostStatus, display_cost
from benchy.domain import ModelRef
from benchy.gateway import Gateway, GatewayConfig, usage_from_sse

# OpenAI-compatible streams put the accounting in the last data chunk when the
# request asks for it. Content deltas come first; the usage chunk has no choices.
STREAM_WITH_USAGE = (
    b'data: {"id":"chatcmpl-test","choices":[{"delta":{"content":"ok"}}]}\n\n'
    b'data: {"id":"chatcmpl-test","choices":[],'
    b'"usage":{"prompt_tokens":7618,"completion_tokens":73}}\n\n'
    b"data: [DONE]\n\n"
)

# Some upstreams send a usage object that is missing one of the two counts.
# Recording the missing count as a measured zero would price an unknown, so the
# gateway must treat the whole usage object as unusable.
STREAM_WITH_PARTIAL_USAGE = (
    b'data: {"id":"chatcmpl-test","choices":[{"delta":{"content":"ok"}}]}\n\n'
    b'data: {"id":"chatcmpl-test","choices":[],"usage":{"prompt_tokens":7618}}\n\n'
    b"data: [DONE]\n\n"
)


class _Capture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):  # silence
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        self.server.bodies.append(body)
        if getattr(self.server, "reject_stream_options", False) and "stream_options" in body:
            # OpenAI-compatible upstreams that predate stream_options reject it
            # with a 400 that names the offending parameter. A gateway must not
            # let that turn into a failed measurement.
            payload = json.dumps(
                {
                    "error": {
                        "message": "Unsupported parameter: 'stream_options' is not supported",
                        "type": "invalid_request_error",
                    }
                }
            ).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if body.get("stream"):
            payload = STREAM_WITH_USAGE
            content_type = "text/event-stream"
        else:
            payload = json.dumps(
                {
                    "id": "chatcmpl-test",
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 5, "completion_tokens": 1},
                }
            ).encode()
            content_type = "application/json"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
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


def test_streamed_usage_chunk_records_exact_token_counts(tmp_path):
    """A streamed call's final SSE usage chunk is provider truth, not an estimate."""
    model = ModelRef(
        endpoint_id="mep_test",
        model_id="test-model",
        price_known=True,
        input_per_1m=1.0,
        output_per_1m=2.0,
    )
    gateway = Gateway(
        GatewayConfig(
            run_id="run_test",
            trial_id="trial_test",
            model=model,
            upstream_base_url="http://127.0.0.1:9",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    record = gateway.record(
        path="/v1/chat/completions",
        request_body={
            "model": "test-model",
            "messages": [{"role": "user", "content": "x" * 40_000}],
            "stream": True,
        },
        response_payload=STREAM_WITH_USAGE,
        status=200,
        duration_s=0.5,
        streamed=True,
    )
    assert record.streamed is True
    assert record.usage_known is True
    assert record.prompt_tokens == 7618
    assert record.completion_tokens == 73
    assert record.cost_usd == pytest.approx(7618 / 1e6 * 1.0 + 73 / 1e6 * 2.0)
    assert record.price_known is True
    assert gateway.stats.prompt_tokens == 7618
    assert gateway.stats.completion_tokens == 73
    assert gateway.stats.unknown_usage_calls == 0


def test_streamed_call_without_usage_invents_no_tokens_and_stays_unknown(tmp_path):
    """No usage chunk means unknown usage: never a fabricated count, never $0.00."""
    model = ModelRef(endpoint_id="mep_unknown", model_id="mystery-model", price_known=False)
    gateway = Gateway(
        GatewayConfig(
            run_id="run_test",
            trial_id="trial_test",
            model=model,
            upstream_base_url="http://127.0.0.1:9",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    payload = (
        b'data: {"choices":[{"delta":{"content":"a streamed answer of real length"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":" and more"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    record = gateway.record(
        path="/v1/chat/completions",
        request_body={
            "model": "mystery-model",
            "messages": [{"role": "user", "content": "x" * 40_000}],
            "stream": True,
        },
        response_payload=payload,
        status=200,
        duration_s=0.5,
        streamed=True,
    )
    assert record.prompt_tokens == 0
    assert record.completion_tokens == 0
    assert record.cost_usd == 0.0
    assert record.price_known is False
    assert record.cost_status == "UNKNOWN"
    assert gateway.stats.unknown_price_calls == 1


def test_streamed_call_without_usage_on_a_priced_model_is_never_priced_at_zero(tmp_path):
    """A known price does not make unknown token usage a measured $0.00.

    The upstream can reject ``stream_options`` (the gateway retries without it),
    so "streamed, no usage" is a normal outcome for a *priced* model. Recording
    0/0 and pricing it would claim a measured cost and keep a USD cap
    unenforceable-but-green; the honest status is UNKNOWN.
    """
    model = ModelRef(
        endpoint_id="mep_priced",
        model_id="priced-model",
        price_known=True,
        input_per_1m=3.0,
        output_per_1m=15.0,
    )
    gateway = Gateway(
        GatewayConfig(
            run_id="run_test",
            trial_id="trial_test",
            model=model,
            upstream_base_url="http://127.0.0.1:9",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    payload = (
        b'data: {"choices":[{"delta":{"content":"a streamed answer of real length"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":" and more"}}]}\n\n'
        b"data: [DONE]\n\n"
    )
    record = gateway.record(
        path="/v1/chat/completions",
        request_body={
            "model": "priced-model",
            "messages": [{"role": "user", "content": "x" * 40_000}],
            "stream": True,
        },
        response_payload=payload,
        status=200,
        duration_s=0.5,
        streamed=True,
    )
    assert record.usage_known is False
    assert record.prompt_tokens == 0
    assert record.completion_tokens == 0
    # The price is not what we made unknown: the missing measurement is the usage.
    assert record.price_known is True
    assert record.cost_status == CostStatus.UNKNOWN.value
    assert gateway.stats.unknown_usage_calls == 1
    assert gateway.stats.unknown_price_calls == 0
    assert gateway.stats.cost_status == CostStatus.UNKNOWN.value
    assert display_cost(gateway.stats.cost_usd, gateway.stats.cost_status) == "unknown"
    assert gateway.stats.to_dict()["usd_cap_enforceable"] is False
    row = json.loads((tmp_path / "gateway.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert row["usage_known"] is False
    assert row["price_known"] is True
    assert row["cost_status"] == CostStatus.UNKNOWN.value


def test_streaming_request_asks_the_upstream_for_usage(tmp_path, upstream):
    gateway = _gateway(upstream, tmp_path, max_completion_tokens=2_000_000)
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(url, {"model": "test-model", "messages": [], "stream": True}) == 200
    finally:
        gateway.stop()

    assert upstream.bodies[0]["stream_options"] == {"include_usage": True}
    rows = (tmp_path / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    logged = json.loads(rows[0])
    assert logged["streamed"] is True
    assert logged["prompt_tokens"] == 7618
    assert logged["completion_tokens"] == 73


@pytest.fixture()
def strict_upstream():
    """An upstream that rejects ``stream_options`` with a named 400."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Capture)
    server.bodies = []
    server.reject_stream_options = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    "partial_usage",
    [
        {"prompt_tokens": 7618},
        {"completion_tokens": 73},
        {"prompt_tokens": 7618, "completion_tokens": None},
    ],
)
def test_partial_usage_chunk_is_not_coerced_to_a_measured_zero(tmp_path, partial_usage):
    """A usage object missing a count is unusable: never record the gap as zero."""
    payload = (
        b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n'
        b"data: "
        + json.dumps({"choices": [], "usage": partial_usage}).encode()
        + b"\n\ndata: [DONE]\n\n"
    )
    assert usage_from_sse(payload) is None

    model = ModelRef(endpoint_id="mep_unknown", model_id="mystery-model", price_known=False)
    gateway = Gateway(
        GatewayConfig(
            run_id="run_test",
            trial_id="trial_test",
            model=model,
            upstream_base_url="http://127.0.0.1:9",
            log_path=tmp_path / "gateway.jsonl",
        )
    )
    record = gateway.record(
        path="/v1/chat/completions",
        request_body={
            "model": "mystery-model",
            "messages": [{"role": "user", "content": "x" * 40_000}],
            "stream": True,
        },
        response_payload=payload,
        status=200,
        duration_s=0.5,
        streamed=True,
    )
    # Neither count is provider truth, so neither is recorded as a measurement.
    assert record.prompt_tokens == 0
    assert record.completion_tokens == 0
    assert record.price_known is False
    assert record.cost_status == "UNKNOWN"
    assert gateway.stats.unknown_price_calls == 1


def test_stream_options_rejected_by_upstream_is_retried_once_without_it(
    tmp_path, strict_upstream
):
    """An upstream that predates stream_options must not fail the measurement."""
    gateway = _gateway(strict_upstream, tmp_path, max_completion_tokens=2_000_000)
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(url, {"model": "test-model", "messages": [], "stream": True}) == 200
    finally:
        gateway.stop()

    assert len(strict_upstream.bodies) == 2
    assert strict_upstream.bodies[0]["stream_options"] == {"include_usage": True}
    assert "stream_options" not in strict_upstream.bodies[1]
    assert strict_upstream.bodies[1]["stream"] is True
    assert gateway.stats.calls == 1
    assert gateway.stats.errors == 0
    rows = (tmp_path / "gateway.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(rows) == 1
    logged = json.loads(rows[0])
    assert logged["status"] == 200
    assert logged["streamed"] is True


def test_non_streaming_request_body_is_unchanged(tmp_path, upstream):
    """Only streaming calls negotiate usage; a JSON call goes out as sent."""
    gateway = _gateway(upstream, tmp_path)
    url = gateway.start() + "/chat/completions"
    try:
        assert _post(
            url,
            {
                "model": "test-model",
                "messages": [],
                "max_tokens": 64,
                "temperature": 0.2,
            },
        ) == 200
    finally:
        gateway.stop()

    body = upstream.bodies[0]
    assert "stream_options" not in body
    assert body["max_tokens"] == 64
    assert body["temperature"] == 0.2
