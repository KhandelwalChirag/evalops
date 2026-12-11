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
    # `local-12` suite fixtures: each task id maps to the artifact its
    # read-derive instruction asks for, so no suite task reaches
    # _UNKNOWN_SOLUTION on the real gateway path.
    "sum-csv-column": {"total.txt": "50\n"},
    "dedupe-lines": {"unique.txt": "alpha\nbeta\ngamma\ndelta\n"},
    "extract-config-field": {"port.txt": "8080\n"},
    "top-word": {"top.txt": "blue\n"},
    "csv-to-jsonl": {
        "rows.jsonl": '{"age":36,"id":1,"name":"Ada"}\n{"age":45,"id":2,"name":"Grace"}\n'
    },
    "epoch-to-iso": {"times.txt": "1970-01-01T00:00:00Z\n1970-01-02T00:00:00Z\n2023-11-14T22:13:20Z\n"},
    "merge-json-settings": {
        "merged.json": '{\n  "a": 1,\n  "b": {\n    "x": 1,\n    "y": 20,\n    "z": 30\n  },\n  "c": 4\n}\n'
    },
    "file-sha256": {
        "digest.txt": "285567acae65d96948d1a8be08d924444a981ab0fdc982884cf0504b5a715901\n"
    },
    "error-lines": {
        "errors.txt": "2026-01-01T00:00:02 ERROR disk full\n2026-01-01T00:00:04 ERROR connection reset\n"
    },
    "range-sum": {"range.txt": "6\n"},
    "sort-semver-lines": {"sorted.txt": "0.9.9\n1.2.0\n1.2.1\n1.10.0\n2.0.0\n"},
    "count-log-levels": {"counts.txt": "ERROR 2\nINFO 2\nWARN 1\n"},
}

_UNKNOWN_SOLUTION = {"response.txt": "done\n"}


def solution_for(task_id: str) -> dict[str, str]:
    return dict(_SOLUTIONS.get(task_id, _UNKNOWN_SOLUTION))


def _aider_file_listing(solution: dict[str, str]) -> str:
    """Aider's deterministic whole-file edit protocol (``--edit-format whole``)."""
    lines: list[str] = []
    for path, content in solution.items():
        lines.extend([path, "```", content.rstrip("\n"), "```", ""])
    return "\n".join(lines)


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(arguments)},
    }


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
        solution = solution_for(task_id or "smoke-check")
        artifact, artifact_content = next(iter(solution.items()))
        tools = [tool for tool in (body.get("tools") or []) if isinstance(tool, dict)]
        tool_names = {
            str(((tool.get("function") or {}).get("name")) or tool.get("name") or "")
            for tool in tools
        }
        has_tool_result = any(
            isinstance(m, dict) and m.get("role") == "tool" for m in messages
        )
        is_mini = "mswea" in text.lower() or "mini-swe-agent" in text.lower()
        called_tools: set[str] = set()
        for message in messages:
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            for call in message.get("tool_calls") or []:
                if isinstance(call, dict):
                    name = (call.get("function") or {}).get("name")
                    if name:
                        called_tools.add(str(name))
        mini_loop = is_mini or ("bash" in called_tools and "write" not in called_tools)
        model = body.get("model") or "fixture-model"
        message: dict[str, Any]
        finish = "stop"
        kind = "text"

        if tools:
            # OpenCode (and other tool-calling agents): drive one real write
            # through the harness, then finish on the tool result.
            if has_tool_result:
                if mini_loop:
                    # mini-swe-agent's default config is a bash-only tool loop.
                    # It requires a tool call on every turn, including the turn
                    # after a successful command. Give it the documented
                    # completion command so the harness exits cleanly instead of
                    # ending on a format error.
                    message = {
                        "role": "assistant",
                        "content": "submitting the completed task",
                        "tool_calls": [
                            _tool_call(
                                f"call_fake_{len(self.calls) + 1}",
                                "bash",
                                {
                                    "command": (
                                        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
                                    ),
                                    "description": "submit the completed task",
                                },
                            )
                        ],
                    }
                    finish = "tool_calls"
                    kind = "bash-tool-finish"
                else:
                    message = {"role": "assistant", "content": "smoke complete"}
                    kind = "tool-result"
            elif "write" in tool_names:
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        _tool_call(
                            f"call_fake_{len(self.calls) + 1}",
                            "write",
                            {
                                "filePath": f"/workspace/{artifact}",
                                "content": artifact_content,
                            },
                        )
                    ],
                }
                finish = "tool_calls"
                kind = "write-tool"
            elif "bash" in tool_names:
                command = (
                    f"mkdir -p /workspace && printf %b "
                    f"{json.dumps(artifact_content)} > {artifact}"
                )
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        _tool_call(
                            f"call_fake_{len(self.calls) + 1}",
                            "bash",
                            {"command": command, "description": "write smoke artifact"},
                        )
                    ],
                }
                finish = "tool_calls"
                kind = "bash-tool"
            else:
                # Unknown tool contract: say so instead of pretending the task
                # succeeded.  The gate will report the missing artifact.
                message = {
                    "role": "assistant",
                    "content": "no deterministic tool protocol for this harness",
                }
                kind = "unsupported-tools"
        elif "mswea_bash_command" in text.lower():
            # mini-swe-agent speaks a text "one bash action per reply" format.
            if "<returncode>" in text or "<output>" in text:
                command = "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT"
            else:
                command = (
                    f"mkdir -p /workspace && printf %b "
                    f"{json.dumps(artifact_content)} > {artifact}"
                )
            message = {
                "role": "assistant",
                "content": (
                    "THOUGHT: deterministic smoke action.\n\n"
                    f"```mswea_bash_command\n{command}\n```\n"
                ),
            }
            kind = "mini-swe-agent"
        elif "expert software developer" in text.lower() or "file listing" in text.lower():
            message = {"role": "assistant", "content": _aider_file_listing(solution)}
            kind = "aider-whole-file"
        elif (
            "return only json" in text.lower()
            or "return the fixture file plan" in text.lower()
        ):
            content = json.dumps(
                {
                    "summary": f"Fixture solution for {task_id or 'task'}",
                    "files": solution,
                },
                sort_keys=True,
            )
            message = {"role": "assistant", "content": content}
            kind = "fixture-json"
        else:
            message = {"role": "assistant", "content": "ok"}
        content = str(message.get("content") or "")
        prompt_tokens = _estimate(text)
        completion_tokens = _estimate(
            content or json.dumps(message.get("tool_calls") or [])
        )
        response = {
            "id": f"chatcmpl-fake-{len(self.calls) + 1}",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": finish,
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
        self.calls.append(
            {
                "model": model,
                "task_id": task_id,
                "kind": kind,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
            }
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
            choice = (response.get("choices") or [{}])[0]
            message = choice.get("message") or {}
            tool_calls = message.get("tool_calls") or []
            if tool_calls:
                delta_calls = []
                for index, call in enumerate(tool_calls):
                    function = call.get("function") or {}
                    delta_calls.append(
                        {
                            "index": index,
                            "id": call.get("id") or f"call_fake_{index}",
                            "type": "function",
                            "function": {
                                "name": function.get("name") or "",
                                "arguments": function.get("arguments") or "{}",
                            },
                        }
                    )
                chunk = dict(base)
                chunk["choices"] = [
                    {
                        "index": 0,
                        "delta": {"role": "assistant", "tool_calls": delta_calls},
                        "finish_reason": None,
                    }
                ]
                data = f"data: {json.dumps(chunk)}\n\n".encode()
                self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
                self.wfile.flush()
                final = dict(base)
                final["choices"] = [
                    {"index": 0, "delta": {}, "finish_reason": "tool_calls"}
                ]
                final["usage"] = response["usage"]
                data = f"data: {json.dumps(final)}\n\n".encode()
                self.wfile.write(f"{len(data):X}\r\n".encode() + data + b"\r\n")
            else:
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
