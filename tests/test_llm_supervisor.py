"""LLM supervisor: proposal-only, validated, fail-safe."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from evalops.supervisor.actions import ActionType
from evalops.supervisor.digest import build_digest
from evalops.supervisor.llm import PROPOSAL_TYPES, LlmSupervisor, LlmSupervisorConfig


class _Upstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    status = 200
    actions: list = []
    last_body: dict = {}

    def log_message(self, *args):
        return

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        type(self).last_body = json.loads(self.rfile.read(length) or b"{}")
        if type(self).status != 200:
            payload = b'{"error":"boom"}'
            self.send_response(type(self).status)
        else:
            content = json.dumps({"actions": type(self).actions})
            payload = json.dumps(
                {"choices": [{"message": {"content": content}}]}
            ).encode()
            self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture()
def upstream():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    _Upstream.status = 200
    _Upstream.actions = []
    _Upstream.last_body = {}
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def supervisor_for(upstream) -> LlmSupervisor:
    return LlmSupervisor(
        LlmSupervisorConfig(
            base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            model="diagnosis-model",
        )
    )


def digest():
    return build_digest(run_id="run-xyz", results=[], budget=5.0, trials_total=10)


def test_forbidden_actions_are_dropped(upstream):
    _Upstream.actions = [
        {"action": "ESCALATE", "reason": "recurring env failure"},
        {"action": "EDIT_TEST", "reason": "make it pass"},       # does not exist
        {"action": "RETRY_UNTIL_PASS", "reason": "nope"},        # does not exist
        {"action": "PROPOSE_RECIPE_PATCH", "reason": "pin pytest"},
    ]
    proposals = supervisor_for(upstream).propose(digest())

    types = [p.type for p in proposals]
    assert ActionType.ESCALATE in types
    assert ActionType.PROPOSE_RECIPE_PATCH in types
    assert len(proposals) == 2
    assert all(p.type in PROPOSAL_TYPES for p in proposals)


def test_digest_is_sent_to_the_model(upstream):
    _Upstream.actions = []
    supervisor_for(upstream).propose(digest())
    body = _Upstream.last_body
    assert body["model"] == "diagnosis-model"
    assert "run-xyz" in body["messages"][1]["content"]


def test_actions_without_reason_are_dropped(upstream):
    _Upstream.actions = [{"action": "ESCALATE", "reason": ""}]
    assert supervisor_for(upstream).propose(digest()) == []


def test_http_error_degrades_to_empty(upstream):
    _Upstream.status = 500
    supervisor = supervisor_for(upstream)
    assert supervisor.propose(digest()) == []
    assert "HTTPError" in supervisor.last_error or "500" in supervisor.last_error


def test_unreachable_endpoint_degrades_to_empty():
    supervisor = LlmSupervisor(
        LlmSupervisorConfig(base_url="http://127.0.0.1:9", model="m", timeout_s=2)
    )
    assert supervisor.propose(digest()) == []
    assert supervisor.last_error


def test_proposals_are_capped(upstream):
    _Upstream.actions = [{"action": "ESCALATE", "reason": f"issue {i}"} for i in range(10)]
    supervisor = LlmSupervisor(
        LlmSupervisorConfig(
            base_url=f"http://127.0.0.1:{upstream.server_address[1]}",
            model="m",
            max_proposals=2,
        )
    )
    assert len(supervisor.propose(digest())) == 2
