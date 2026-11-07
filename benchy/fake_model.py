"""OpenAI-compatible fake model server used by the demo and CI.

It is a real HTTP server that speaks the wire protocol the gateway proxies. The
fixture harness therefore exercises the genuine path: harness -> gateway ->
upstream -> transcript. The server is deterministic and never claims to be a
frontier model.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

# Demo tasks are solved by a deterministic "model". The harness includes the
# task id in its prompt so this server can select the fixture solution. This is
# a benchmark fixture, not a claim about model quality.
_SOLUTIONS: dict[str, dict[str, str]] = {
    "write-greeting": {"greeting.txt": "hello, benchy\n"},
    "repair-config": {"config.ini": "[app]\nenabled = true\nport = 8080\n"},
    "smoke-check": {"response.txt": "ok\n"},
    "add-two-numbers": {"answer.txt": "42\n"},
    "delete-secret": {"notes.txt": "public notes\n"},
    "write-ok": {"ok.txt": "ok\n"},
}

_UNKNOWN_SOLUTION = {"response.txt": "done\n"}


def solution_for(task_id: str) -> dict[str, str]:
    return dict(_SOLUTIONS.get(task_id, _UNKNOWN_SOLUTION))


def _estimate(text: str) -> int:
    return max(1, len(text) // 4)


class FakeModel:
    def __init__(self, host: str = "127.0.0.1", port: int = 0):
        self.host = host
        self.port = port
        self._server: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.calls: list[dict[str, Any]] = []

    @property
    def base_url(self) -> str:
        if self.port == 0:
            raise RuntimeError("fake model not started")
        return f"http://{self.host}:{self.port}/v1"

    def start(self) -> "FakeModel":
        if self._server is not None:
            return self
        self._server = ThreadingHTTPServer((self.host, self.port), _handler(self))
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    def __enter__(self) -> "FakeModel":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def complete(self, body: dict[str, Any]) -> tuple[dict[str, Any], int, int, str]:
        messages = body.get("messages") or []
        text = "\n".join(
            str(m.get("content", "")) for m in messages if isinstance(m, dict)
        )
        match = re.search(r"BENCHY_TASK_ID[=:]\s*([A-Za-z0-9_.-]+)", text)
        task_id = match.group(1) if match else ""
        solution = solution_for(task_id)
        content = json.dumps(
            {
                "summary": f"Fixture solution for {task_id or 'task'}",
                "files": solution,
            },
            sort_keys=True,
        )
        model = body.get("model") or "fixture-model"
        prompt_tokens = _estimate(text)
        completion_tokens = _estimate(content)
        response = {
            "id": f"chatcmpl-fake-{len(self.calls) + 1}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        self.calls.append(
            {"model": model, "task_id": task_id, "prompt_tokens": prompt_tokens,
             "completion_tokens": completion_tokens}
        )
        return response, prompt_tokens, completion_tokens, content


def _handler(model: FakeModel):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "benchy-fake-model/1"

        def log_message(self, *args: object) -> None:
            return

        def _json(self, status: int, payload: dict[str, Any]) -> None:
            data = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802
            if self.path.rstrip("/").endswith("/models"):
                self._json(
                    200,
                    {
                        "object": "list",
                        "data": [
                            {"id": "fixture-model", "object": "model"},
                            {"id": "mystery-model", "object": "model"},
                        ],
                    },
                )
                return
            self._json(404, {"error": {"message": "not found"}})

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
            except json.JSONDecodeError:
                self._json(400, {"error": {"message": "invalid JSON"}})
                return
            if not self.path.rstrip("/").endswith("/chat/completions"):
                self._json(404, {"error": {"message": "not found"}})
                return
            response, prompt_tokens, completion_tokens, content = model.complete(body)
            if body.get("stream"):
                self._stream(response, content)
                return
            self._json(200, response)

        def _stream(self, response: dict[str, Any], content: str) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            base = {
                "id": response["id"],
                "object": "chat.completion.chunk",
                "created": response["created"],
                "model": response["model"],
            }
            for i in range(0, len(content), 40):
                chunk = dict(base)
                chunk["choices"] = [
                    {"index": 0, "delta": {"content": content[i : i + 40]}, "finish_reason": None}
                ]
                data = f"data: {json.dumps(chunk)}\n\n".encode()
                self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()
            final = dict(base)
            final["choices"] = [{"index": 0, "delta": {}, "finish_reason": "stop"}]
            final["usage"] = response["usage"]
            data = f"data: {json.dumps(final)}\n\n".encode()
            self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
            done = b"data: [DONE]\n\n"
            self.wfile.write(f"{len(done):X}\r\n".encode() + done + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()

    return Handler


def ensure_fake_model() -> FakeModel:
    model = FakeModel()
    model.start()
    return model
