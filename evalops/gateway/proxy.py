"""OpenAI-compatible logging proxy.

Point a harness's `OPENAI_API_BASE` at a per-trial instance of this proxy and
every model call is transcribed and costed — regardless of which harness made
it. This is the control point for transcripts, cost attribution, and the
budget kill-switch (design doc §3, D3).

Design notes (v0):
- One proxy instance per trial (unique port, run/trial ids baked in). No
  header plumbing for identity.
- Non-streaming and streaming (`text/event-stream`) responses are relayed in
  real time. Streaming usage is captured when the provider emits it;
  otherwise token counts are estimated (~4 chars/token) and flagged via
  `price_known` (the report surfaces unknown-price calls rather than pretending
  the cost is zero).
- The proxy is a pass-through: it must not alter requests or responses.
"""

from __future__ import annotations

import gzip
import json
import socket
import threading
import time
import urllib.error
import urllib.request
import zlib
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, Optional

from evalops.gateway.base import GatewayRecorder, estimate_tokens

_HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}


@dataclass
class GatewayConfig:
    upstream_base_url: str
    run_id: str
    trial_id: str
    log_path: str | Path
    api_key: str = ""
    timeout_s: float = 600.0
    advertise_host: str = "127.0.0.1"


@dataclass
class _CallState:
    model: str = "unknown"
    started: float = field(default_factory=time.time)
    streamed: bool = False
    usage: Optional[dict] = None
    text_parts: list[str] = field(default_factory=list)


@dataclass
class ForwardedResponse:
    status: int
    headers: dict[str, str]
    body: Iterator[bytes]
    state: Optional[_CallState] = None
    logged: bool = False  # True when this path already wrote a record


def _decompress(payload: bytes) -> bytes:
    """Transparently undo gzip/deflate so usage can be read from the body."""
    if payload[:2] == b"\x1f\x8b":
        try:
            return gzip.decompress(payload)
        except OSError:
            return payload
    if payload[:1] == b"\x78":  # zlib header
        try:
            return zlib.decompress(payload)
        except zlib.error:
            return payload
    return payload


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class GatewayProxy:
    def __init__(self, config: GatewayConfig):
        self.config = config
        self.recorder = GatewayRecorder(config.log_path)
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.port: Optional[int] = None

    # -- lifecycle ------------------------------------------------------------

    def start(self) -> str:
        """Start serving; returns the OpenAI-compatible base URL for harnesses."""
        handler = _make_handler(self)
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    @property
    def base_url(self) -> str:
        if self.port is None:
            raise RuntimeError("proxy not started")
        return f"http://{self.config.advertise_host}:{self.port}/v1"

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "GatewayProxy":
        self.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop()

    # -- forwarding -------------------------------------------------------------

    def target_url(self, path: str) -> str:
        base = self.config.upstream_base_url.rstrip("/")
        if base.endswith("/v1") and path.startswith("/v1"):
            path = path[3:] or "/"
        return base + path

    def forward(self, method: str, path: str, headers: dict[str, str], body: bytes) -> ForwardedResponse:
        url = self.target_url(path)
        request = urllib.request.Request(url=url, data=body if body else None, method=method)
        for key, value in headers.items():
            lower = key.lower()
            if lower in _HOP_BY_HOP:
                continue
            if lower == "authorization" and self.config.api_key:
                # The gateway owns upstream credentials. A harness inside the
                # sandbox only ever holds a placeholder, so relaying its header
                # would either 401 upstream or leak the real key onward.
                continue
            request.add_header(key, value)
        if self.config.api_key:
            request.add_header("Authorization", f"Bearer {self.config.api_key}")

        state = _CallState(model=_body_model(body))
        try:
            response = urllib.request.urlopen(request, timeout=self.config.timeout_s)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            resp_headers = {"Content-Type": exc.headers.get("Content-Type", "application/json")}
            self.recorder.record(
                run_id=self.config.run_id, trial_id=self.config.trial_id, model=state.model,
                prompt_tokens=0, completion_tokens=0, status=exc.code,
                duration_s=time.time() - state.started, path=path,
                error=payload.decode("utf-8", errors="replace")[:500],
            )
            return ForwardedResponse(exc.code, resp_headers, iter([payload]), state=None, logged=True)
        except urllib.error.URLError as exc:
            payload = json.dumps(
                {"error": {"message": f"evalops gateway: upstream unreachable: {exc.reason}"}}
            ).encode()
            self.recorder.record(
                run_id=self.config.run_id, trial_id=self.config.trial_id, model=state.model,
                prompt_tokens=0, completion_tokens=0, status=502,
                duration_s=time.time() - state.started, path=path,
                error=f"upstream unreachable: {exc.reason}",
            )
            return ForwardedResponse(502, {"Content-Type": "application/json"}, iter([payload]), state=None, logged=True)

        resp_headers = {k: v for k, v in response.headers.items() if k.lower() not in _HOP_BY_HOP}
        state.streamed = "text/event-stream" in (response.headers.get("Content-Type") or "")
        return ForwardedResponse(response.status, resp_headers, response, state=state)

    # -- usage capture ----------------------------------------------------------

    def note_response_body(self, state: _CallState, payload: bytes) -> None:
        """Parse a non-streaming JSON response for usage/content.

        Logging must never break the call: providers gzip their responses when
        the client advertises it, and a parse failure here previously raised
        inside the relay thread and reset the harness connection.
        """
        payload = _decompress(payload)
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(data, dict):
            return
        if data.get("usage"):
            state.usage = data["usage"]
        for choice in data.get("choices") or []:
            message = (choice or {}).get("message") or {}
            content = message.get("content")
            if content:
                state.text_parts.append(content)

    def note_stream_chunk(self, state: _CallState, chunk: bytes) -> None:
        if b"data:" not in chunk:
            return
        for line in chunk.split(b"\n"):
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            payload = line[5:].strip()
            if payload == b"[DONE]":
                continue
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("usage"):
                state.usage = data["usage"]
            for choice in data.get("choices", []) or []:
                delta = (choice or {}).get("delta") or {}
                content = delta.get("content")
                if content:
                    state.text_parts.append(content)

    def finish_call(self, state: _CallState, status: int) -> None:
        usage = state.usage or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        completion_tokens = int(usage.get("completion_tokens") or 0)
        if not prompt_tokens and not completion_tokens:
            completion_tokens = estimate_tokens("".join(state.text_parts)) if state.text_parts else 0
            prompt_tokens = 0
        self.recorder.record(
            run_id=self.config.run_id, trial_id=self.config.trial_id, model=state.model,
            prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, status=status,
            duration_s=time.time() - state.started, streamed=state.streamed,
        )


def _body_model(body: bytes) -> str:
    try:
        return json.loads(body.decode("utf-8")).get("model", "unknown") or "unknown"
    except Exception:
        return "unknown"


def _make_handler(proxy: GatewayProxy):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "evalops-gateway/0.1"

        def log_message(self, *args: object) -> None:
            return

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def do_GET(self) -> None:  # noqa: N802
            self._relay("GET")

        def do_POST(self) -> None:  # noqa: N802
            self._relay("POST")

        def _relay(self, method: str) -> None:
            body = self._read_body()
            reply = proxy.forward(method, self.path, {k: v for k, v in self.headers.items()}, body)

            if reply.logged or reply.state is None or not reply.state.streamed or reply.status >= 400:
                payload = b"".join(reply.body)
                self.send_response(reply.status)
                for key, value in reply.headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                if reply.state is not None and not reply.logged:
                    if not reply.state.streamed and reply.status < 400:
                        proxy.note_response_body(reply.state, payload)
                    proxy.finish_call(reply.state, reply.status)
                return

            # Streaming relay: real-time chunked pass-through with usage capture.
            self.send_response(reply.status)
            for key, value in reply.headers.items():
                self.send_header(key, value)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                for chunk in reply.body:
                    proxy.note_stream_chunk(reply.state, chunk)
                    self.wfile.write(f"{len(chunk):X}\r\n".encode())
                    self.wfile.write(chunk)
                    self.wfile.write(b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
            finally:
                proxy.finish_call(reply.state, reply.status)

    return Handler
