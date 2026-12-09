"""Isolation guard for the test suite: the product's default port is off-limits.

Two things are *live* while this suite runs: the product API on the default
`127.0.0.1:8787` (the console a stranger opens after the launch post) and
whatever process owns it. A test may start its own server, but it must never
bind the product default port and must never signal a process it did not start
(t_64ffb812: two orderly uvicorn shutdowns of the live API had to be proved not
to be the suite's doing, and the suite had nothing that could prove it).

The rules are mechanical, not advisory:

* ``socket.socket.bind`` refuses the product default port;
* ``os.kill``/``os.killpg`` refuse any signal other than 0 aimed at a pid this
  session did not spawn;
* the listener that owns the default port at session start is fingerprinted
  (the kernel's socket inode, so a restart is visible as a different socket)
  and re-checked at session end.

It stays quiet where it cannot judge: no default-port listener, or no
``/proc/net/tcp`` (a non-Linux host), means nothing is asserted.
"""

from __future__ import annotations

import os
import socket
import subprocess
from dataclasses import dataclass, field

DEFAULT_PORT_ENV = "BENCHY_PORT"


def product_default_port() -> int:
    """The product's *default* port, taken from the product, not from a copy.

    ``Settings.port`` is the shipped default; ``BENCHY_PORT`` is an operator
    override and is deliberately ignored here -- an override is exactly the
    distinct test port the gate pins, and banning it would ban the fix.
    """
    try:
        from benchy.config import Settings

        return int(Settings.__dataclass_fields__["port"].default)
    except Exception:  # pragma: no cover - product import must not break a guard
        return 8787


def listen_inodes(port: int) -> frozenset[str]:
    """Inodes of the sockets LISTENing on ``port``, from the kernel's own view.

    An empty set means "nobody is listening" -- either no server, or a host
    without ``/proc/net/tcp`` (where this guard makes no claim).
    """
    inodes: set[str] = set()
    for name in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(name, encoding="ascii") as handle:
                rows = handle.read().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) < 10 or fields[3] != "0A":  # 0A == TCP_LISTEN
                continue
            try:
                if int(fields[1].rsplit(":", 1)[1], 16) != port:
                    continue
            except (IndexError, ValueError):
                continue
            inodes.add(fields[9])
    return frozenset(inodes)


def _port_of(address: object) -> int | None:
    if isinstance(address, tuple) and len(address) >= 2:
        port = address[1]
        return port if isinstance(port, int) else None
    return None


@dataclass
class IsolationGuard:
    """Deny-list around the two ways a test can reach a foreign live server."""

    port: int
    spawned: set[int] = field(default_factory=set)
    before: frozenset[str] = frozenset()
    strict: bool = False
    _restore: list = field(default_factory=list)

    # -- lifecycle ---------------------------------------------------------
    def install(self) -> None:
        """Swap in the guarded bind/kill and start recording our own children."""
        before = listen_inodes(self.port)
        self.before = before
        original_bind = socket.socket.bind
        original_kill = os.kill
        # `killpg` is POSIX-only; the guard still applies where the host has it.
        original_killpg = getattr(os, "killpg", None)
        original_popen_init = subprocess.Popen.__init__

        def bind(sock, address):
            if _port_of(address) == self.port:
                raise AssertionError(
                    f"a test tried to bind the product default port {self.port}: "
                    "tests start their own server on an ephemeral or explicitly "
                    "pinned port, never on the live console (t_64ffb812)"
                )
            return original_bind(sock, address)

        def kill(pid, sig):
            self._refuse(pid, sig, "pid")
            return original_kill(pid, sig)

        def popen_init(popen, *args, **kwargs):
            original_popen_init(popen, *args, **kwargs)
            pid = getattr(popen, "pid", None)
            if isinstance(pid, int):
                self.spawned.add(pid)

        self._swap(socket.socket, "bind", bind)
        self._swap(os, "kill", kill)
        if original_killpg is not None:

            def killpg(pgid, sig):
                self._refuse(pgid, sig, "process group")
                return original_killpg(pgid, sig)

            self._swap(os, "killpg", killpg)
        self._swap(subprocess.Popen, "__init__", popen_init)

    def uninstall(self) -> None:
        for owner, name, original in reversed(self._restore):
            setattr(owner, name, original)
        self._restore.clear()

    def _swap(self, owner: object, name: str, replacement) -> None:
        self._restore.append((owner, name, getattr(owner, name)))
        setattr(owner, name, replacement)

    # -- the kill rule -----------------------------------------------------
    def _refuse(self, target: int, sig: int, kind: str) -> None:
        if sig == 0 or self.may_signal(target):
            return
        raise AssertionError(
            f"a test sent signal {sig} to {kind} {target}, which it did not "
            "start: a test may only stop its own children (t_64ffb812)"
        )

    def may_signal(self, pid: int) -> bool:
        """True only for a pid/pgid this session created (or for ourselves)."""
        return pid in self.spawned or pid == os.getpid()

    # -- session-end verdict ----------------------------------------------
    def verify_untouched(self) -> str:
        """Describe a change to the default-port listener; ``""`` when untouched.

        A change is *reported*, not raised: this suite cannot author a foreign
        kill (``os.kill``/``os.killpg`` on a pid it did not spawn already
        raise), while a sanctioned operator restart -- ``benchy-service
        restart`` -- must not turn an unrelated PR red. ``strict`` makes the
        report fatal for an audit that wants it; either way the caller prints
        the line, and the gate captures stderr into ``ops/reports/ci/*.log``.
        """
        if not self.before:
            return ""  # nothing was listening, or this host cannot tell
        after = listen_inodes(self.port)
        if after == self.before:
            return ""
        if not after:
            detail = "nothing is listening on it now"
        else:
            detail = f"a different socket ({', '.join(sorted(after))}) holds it"
        message = (
            f"the server on the product default port {self.port} changed while "
            f"this suite ran: {detail}. This session provably did not signal it "
            "(an unspawned pid is refused), so read it as an external stop or "
            "restart -- the incident shape t_64ffb812 documents."
        )
        if self.strict:
            raise AssertionError(message)
        return message
