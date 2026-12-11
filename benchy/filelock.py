"""Cross-process exclusive locks over files in the local Benchy home.

A ``threading`` lock excludes only the threads of one interpreter.  Every
benchy command pointed at the same home is its own process with its own
locks -- ``benchy up`` serves the API and hosts a worker, but a second
``benchy run``, ``benchy worker`` or ``benchy verify`` is another process --
so single-flight work that writes shared files has to be excluded across
processes too.

That is how one run collected two finalizers: both processes saw the same
terminal trials, both exported into ``runs/<id>/bundle``, one verified a
bundle the other was rewriting, recorded ``FAILED`` -- terminal in
``RUN_TRANSITIONS`` -- and that write outlived the COMPLETED report the other
finalizer sealed.  See ``tests/benchy/test_benchy_finalize_race.py``.

The lock is an advisory whole-file lock on a file under ``<home>/locks``.
POSIX uses ``flock``; Windows uses ``msvcrt.locking`` on the first byte.  Both
are per open file description/handle, so two processes -- and two services in
one process that opened the file separately -- exclude each other.  A
process-local ``RLock`` keyed by the resolved path keeps same-process callers
from depending on that platform detail, and makes nested acquisition by one
thread reentrant instead of self-deadlocking.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from benchy.errors import Conflict

try:  # POSIX
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None  # type: ignore[assignment]

try:  # Windows
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None  # type: ignore[assignment]

DEFAULT_TIMEOUT_S = 900.0
DEFAULT_POLL_S = 0.05

_LOCAL_LOCKS: dict[str, threading.RLock] = {}
_LOCAL_GUARD = threading.Lock()
_HELD = threading.local()


def _local_lock(key: str) -> threading.RLock:
    with _LOCAL_GUARD:
        return _LOCAL_LOCKS.setdefault(key, threading.RLock())


def _held_depth(key: str) -> int:
    depths = getattr(_HELD, "depths", None)
    if depths is None:
        return 0
    return int(depths.get(key, 0))


def _set_held(key: str, depth: int) -> None:
    depths = getattr(_HELD, "depths", None)
    if depths is None:
        depths = {}
        _HELD.depths = depths
    depths[key] = depth


def _try_acquire(handle) -> bool:
    """Non-blocking acquisition. True when this handle now owns the lock."""
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
    if msvcrt is not None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False
    # No OS primitive available: the process-local lock is the only exclusion.
    return True


def _release(handle) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
    elif msvcrt is not None:
        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def exclusive_file_lock(
    path: str | Path,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    poll_s: float = DEFAULT_POLL_S,
    what: str = "",
) -> Iterator[None]:
    """Hold an exclusive lock on ``path`` until the block exits.

    Blocks up to ``timeout_s``; a timeout raises :class:`Conflict` instead of
    proceeding unlocked, because entering a critical section without the lock
    is the bug this exists to prevent.
    """
    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    key = str(lock_path.resolve())
    label = what or key

    if _held_depth(key):
        # Same thread already holds it: nested use must not self-deadlock on a
        # second file description.
        _set_held(key, _held_depth(key) + 1)
        try:
            yield
        finally:
            _set_held(key, _held_depth(key) - 1)
        return

    local = _local_lock(key)
    if not local.acquire(timeout=max(0.001, timeout_s)):
        raise Conflict(f"timed out waiting for the local lock ({label})")
    handle = None
    try:
        handle = open(lock_path, "a+b")
        deadline = time.monotonic() + max(0.0, timeout_s)
        while not _try_acquire(handle):
            if time.monotonic() >= deadline:
                raise Conflict(
                    f"timed out waiting for the file lock {lock_path} ({label})"
                )
            time.sleep(poll_s)
        _set_held(key, 1)
        try:
            yield
        finally:
            _set_held(key, 0)
            _release(handle)
    finally:
        if handle is not None:
            handle.close()
        local.release()
