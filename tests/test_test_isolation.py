"""The isolation guard itself: it must refuse, and it must not cry wolf.

A guard nobody tests is a comment. These cases drive ``tests/_isolation.py``
directly, on ephemeral ports, so they need no live product server:

* binding the product default port is refused, before the kernel sees it;
* a non-zero signal to a pid this session did not spawn is refused;
* a signal to a child this session did spawn is allowed (the browser E2E's
  teardown depends on that, as does the local sandbox's own killpg);
* the listener fingerprint is what tells "same server" from "a different one".
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from _isolation import IsolationGuard, listen_inodes, product_default_port


def _fake_proc(port: int, inodes: tuple[str, ...]) -> str:
    rows = ["  sl  local_address rem_address   st tx_queue rx_queue tr tm->when "
            "retrnsmt   uid  timeout inode"]
    for inode in inodes:
        rows.append(
            f"   0: 0100007F:{port:04X} 00000000:0000 0A 00000000:00000000 "
            f"00:00000000 00000000  1000        0 {inode} 1 0000000000000000 100 0 0 10 0"
        )
    # A listener on another port must never be counted.
    rows.append(
        f"   1: 0100007F:{port + 1:04X} 00000000:0000 0A 00000000:00000000 "
        f"00:00000000 00000000  1000        0 999 1 0000000000000000 100 0 0 10 0"
    )
    return "\n".join(rows) + "\n"


def test_product_default_port_comes_from_the_product():
    from benchy.config import Settings

    assert product_default_port() == int(Settings.__dataclass_fields__["port"].default)
    assert product_default_port() != 0


def test_listener_fingerprint_reads_the_kernel_table(tmp_path, monkeypatch):
    table = tmp_path / "tcp"
    table.write_text(_fake_proc(8801, ("111", "222")), encoding="utf-8")
    real_open = open

    def fake_open(path, *args, **kwargs):
        if path == "/proc/net/tcp":
            return real_open(table, *args, **kwargs)
        if path == "/proc/net/tcp6":
            raise FileNotFoundError(path)
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", fake_open)
    assert listen_inodes(8801) == frozenset({"111", "222"})
    # The decoy row listens on 8802, so the parse is port-specific, not "any 0A".
    assert listen_inodes(8802) == frozenset({"999"})
    assert listen_inodes(8888) == frozenset()


def test_a_foreign_listener_changes_the_fingerprint():
    """The two servers differ by socket inode, which is the whole verdict."""
    def serve(port: int) -> ThreadingHTTPServer:
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - stdlib handler API
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, format, *args) -> None:  # noqa: A002
                pass

        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return server

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    first = serve(port)
    try:
        before = listen_inodes(port)
        assert before, "a live listener must be visible in /proc/net/tcp"
    finally:
        first.shutdown()
        first.server_close()
    second = serve(port)
    try:
        assert listen_inodes(port) != before
    finally:
        second.shutdown()
        second.server_close()


def test_binding_the_product_default_port_is_refused():
    guard = IsolationGuard(product_default_port())
    guard.install()
    try:
        with pytest.raises(AssertionError, match="product default port"):
            socket.socket().bind(("127.0.0.1", product_default_port()))
        # ... and an ephemeral bind still works: the guard bans one port only.
        with socket.socket() as ok:
            ok.bind(("127.0.0.1", 0))
            assert ok.getsockname()[1] != product_default_port()
    finally:
        guard.uninstall()


def test_signalling_a_process_this_session_did_not_start_is_refused():
    guard = IsolationGuard(product_default_port())
    guard.install()
    try:
        # Our own pid is allowed (it stops nothing foreign) ...
        os.kill(os.getpid(), 0)
        # ... a child we spawned is allowed ...
        child = subprocess.Popen(["sleep", "5"])
        try:
            assert guard.may_signal(child.pid)
            os.kill(child.pid, 0)
        finally:
            child.kill()
            child.wait(timeout=10)
        # ... and an unrelated pid is not. pid 1 is never ours.
        foreign = 1 if os.getpid() != 1 else 2
        assert not guard.may_signal(foreign)
        with pytest.raises(AssertionError, match="did not start"):
            os.kill(foreign, 15)
    finally:
        guard.uninstall()


def test_a_changed_default_port_server_is_reported(monkeypatch):
    """An external restart must be *named*, not charged to this PR."""
    guard = IsolationGuard(product_default_port())
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset({"before"}))
    guard.install()
    guard.uninstall()
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset())
    message = guard.verify_untouched()
    assert "nothing is listening on it now" in message
    # ... and strict mode turns the same report into a failure for an audit.
    strict = IsolationGuard(product_default_port(), strict=True)
    strict.before = frozenset({"before"})
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset({"other"}))
    with pytest.raises(AssertionError, match="changed while this suite ran"):
        strict.verify_untouched()


def test_an_untouched_default_port_server_reports_nothing(monkeypatch):
    guard = IsolationGuard(product_default_port())
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset({"same"}))
    guard.install()
    guard.uninstall()
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset({"same"}))
    assert guard.verify_untouched() == ""


def test_no_default_port_listener_means_no_claim(monkeypatch):
    """On a host where nothing listens, the guard must stay silent."""
    monkeypatch.setattr("_isolation.listen_inodes", lambda port: frozenset())
    guard = IsolationGuard(product_default_port(), strict=True)
    guard.install()
    guard.uninstall()
    assert guard.verify_untouched() == ""  # no listener before -> nothing to protect
