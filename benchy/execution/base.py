"""Sandbox group contract and filesystem-diff helpers.

The unit of isolation is one fresh group per trial. The verifier always gets a
second, fresh group. Groups are destroyed on every exit path.
"""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from benchy.hashing import hash_tree
from evalops.core.hashing import DEFAULT_EXCLUDES, sha256_file

# The harness tree is addressable with one path on both drivers: Docker has it
# at ``/opt/benchy-harness`` and ``LocalGroup.map_path`` maps that exact string
# to ``<root>/harness``. A relative path would map to the *workspace* and hash
# the wrong tree (or raise FileNotFoundError), so this constant is absolute on
# purpose — do not "simplify" it back.
HARNESS_TREE_PATH = "/opt/benchy-harness"


class SandboxError(RuntimeError):
    """Provisioning/exec/collection failure in the execution plane."""


class SandboxOOM(SandboxError):
    """The sandbox was killed for memory exhaustion (or a planted OOM)."""


class SandboxTimeout(SandboxError):
    """The command exceeded its wall-clock budget."""


class SandboxDestroyed(SandboxError):
    pass


@dataclass
class ExecResult:
    exit_code: int
    stdout: str = ""
    stderr: str = ""
    duration_s: float = 0.0
    timed_out: bool = False
    oom_killed: bool = False

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def combined(self) -> str:
        return (self.stdout + ("\n" if self.stdout and self.stderr else "") + self.stderr).strip()


@dataclass
class GroupStats:
    oom_killed: bool = False
    exit_code: int = 0
    peak_memory_kb: int = 0
    pids: int = 0
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "oom_killed": self.oom_killed,
            "exit_code": self.exit_code,
            "peak_memory_kb": self.peak_memory_kb,
            "pids": self.pids,
            **self.extra,
        }


def safe_relative(path: str) -> str:
    """Normalise a declared workspace path and reject escapes."""
    cleaned = path.strip().replace("\\", "/")
    if cleaned.startswith("/workspace/"):
        cleaned = cleaned[len("/workspace/") :]
    elif cleaned == "/workspace":
        cleaned = ""
    cleaned = cleaned.lstrip("/")
    parts = [part for part in cleaned.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise SandboxError(f"path escapes the sandbox: {path!r}")
    return "/".join(parts)


def seed_file(root: Path, relative: str, content: str) -> Path:
    target = root / safe_relative(relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def snapshot_tree(root: Path) -> dict[str, str]:
    """Text snapshot used for diffing. Binary files are hashed, not inlined."""
    result: dict[str, str] = {}
    if not root.exists():
        return result
    for path in sorted(root.rglob("*")):
        if not path.is_file() or ".git" in path.parts:
            continue
        relative = path.relative_to(root).as_posix()
        try:
            result[relative] = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            result[relative] = f"<binary:{path.stat().st_size}>"
    return result


def snapshot_file_hashes(
    root: Path, excludes: Iterable[str] = DEFAULT_EXCLUDES
) -> dict[str, str]:
    """``relative path -> sha256`` for a tree, using ``hash_tree``'s predicate.

    The digest itself comes from ``group.tree_hash`` (each driver keeps its own
    canonical form); this map only exists so a mismatch can name the paths that
    moved. ``DEFAULT_EXCLUDES`` is applied so interpreter caches
    (``__pycache__``, ``.venv``, ``node_modules``) cannot false-positive.
    """
    result: dict[str, str] = {}
    if not root.exists():
        return result
    excluded = frozenset(excludes)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in excluded)
        for name in sorted(filenames):
            path = Path(dirpath) / name
            relative = path.relative_to(root).as_posix()
            try:
                result[relative] = sha256_file(path)
            except OSError:
                result[relative] = "unreadable"
    return result


def harness_tree_hash(group: Any) -> str:
    """§1.4 surface 1: the harness-tree digest, one call on both drivers."""
    return group.tree_hash(HARNESS_TREE_PATH)


def harness_tree_snapshot(group: Any) -> dict[str, str]:
    """The per-file map behind :func:`harness_tree_hash` (for ``changed_paths``)."""
    return group.tree_file_hashes(HARNESS_TREE_PATH)


def build_fsdiff(baseline: dict[str, str], current: dict[str, str]) -> str:
    changes: dict[str, Optional[str]] = {}
    for path, content in current.items():
        if baseline.get(path) != content:
            changes[path] = content
    for path in baseline:
        if path not in current:
            changes[path] = None
    return json.dumps(
        {"format": "fsdiff/1", "changes": {key: changes[key] for key in sorted(changes)}},
        sort_keys=True,
        separators=(",", ":"),
    )


def apply_fsdiff(root: Path, patch: str) -> list[str]:
    text = (patch or "").strip()
    if not text:
        return []
    if not text.startswith("{"):
        raise SandboxError("not a filesystem diff patch")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise SandboxError(f"invalid fsdiff: {exc}") from exc
    if payload.get("format") != "fsdiff/1":
        raise SandboxError("unknown patch format (expected fsdiff/1)")
    changes = payload.get("changes")
    if not isinstance(changes, dict):
        raise SandboxError("invalid fsdiff: changes must be an object")
    touched: list[str] = []
    for relative, content in changes.items():
        target = root / safe_relative(str(relative))
        if content is None:
            if target.exists():
                target.unlink()
            touched.append(str(relative))
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        touched.append(str(relative))
    return touched


def write_harness(source: Path, destination: Path, subdir: str = ".") -> None:
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True, exist_ok=True)
    origin = source / subdir if subdir not in ("", ".") else source
    if not origin.exists():
        raise SandboxError(f"harness subdirectory not found: {origin}")
    ignore = shutil.ignore_patterns(
        ".git", "__pycache__", "*.pyc", ".venv", "node_modules",
        ".env", ".env.*", "*.pem", "*.key", "id_rsa*", ".aws", ".ssh",
    )
    for child in origin.iterdir():
        target = destination / child.name
        if child.is_dir():
            shutil.copytree(child, target, ignore=ignore)
        else:
            shutil.copy2(child, target)


class LocalGroup:
    """A filesystem sandbox with per-command limits, used for local process runs.

    This is a convenience local runtime, not a security boundary. Docker mode is
    the isolated runtime; the API labels which runtime a run used.

    Network posture: the process runtime shares the host network by
    definition (see ``benchy.network_policy.LOCAL_PROCESS_DISCLOSURE``).  The
    egress policy is therefore *modeled* (declared hosts are validated and
    denials audited) but not kernel-enforced.  Do not claim an egress
    boundary for this driver.
    """

    driver = "process"
    network_enforcement = "modeled (host networking, no boundary)"
    network_disclosure = (
        "Local process runtime shares the host network and filesystem limits are "
        "ulimits only; it is not an egress or isolation boundary. Use Docker mode "
        "for untrusted harnesses."
    )

    def __init__(
        self,
        *,
        group_id: str,
        run_id: str,
        trial_id: str,
        recipe_id: str,
        node_id: str,
        purpose: str,
        root: Path,
        memory_mb: int = 1024,
        cpus: float = 1.0,
        timeout_s: int = 900,
    ):
        self.group_id = group_id
        self.run_id = run_id
        self.trial_id = trial_id
        self.recipe_id = recipe_id
        self.node_id = node_id
        self.purpose = purpose
        self.root = root
        self.workspace = root / "workspace"
        self.harness_dir = root / "harness"
        self.home = root / "home"
        self.tmp = root / "tmp"
        self.bin_dir = root / "bin"
        self.memory_mb = memory_mb
        self.cpus = cpus
        self.timeout_s = timeout_s
        for path in (self.root, self.workspace, self.home, self.tmp, self.bin_dir):
            path.mkdir(parents=True, exist_ok=True)
        self._install_python_shim()
        self._baseline: dict[str, str] = {}
        self._destroyed = False
        self._stats = GroupStats()
        self._logs: list[str] = []
        self._snapshot_taken = False

    # -- provisioning -----------------------------------------------------

    def _install_python_shim(self) -> None:
        python = shutil.which("python") or shutil.which("python3")
        if not python:
            return
        for name in ("python", "python3"):
            link = self.bin_dir / name
            if not link.exists() and not link.is_symlink():
                try:
                    link.symlink_to(python)
                except OSError:
                    pass
        # A pip shim that installs into the group-local prefix, never the host.
        pip = self.bin_dir / "pip"
        if not pip.exists():
            pip.write_text(
                "#!/bin/sh\nexec " + python + " -m pip --target \"$BENCHY_SANDBOX_PYTHON\" \"$@\"\n",
                encoding="utf-8",
            )
            pip.chmod(0o755)

    def seed(self, files: dict[str, str]) -> None:
        for path, content in files.items():
            seed_file(self.workspace, path, str(content))

    def copy_harness(self, source: str | Path, subdir: str = ".") -> None:
        write_harness(Path(source), self.harness_dir, subdir)

    def take_baseline(self) -> None:
        self._baseline = snapshot_tree(self.workspace)
        self._snapshot_taken = True

    def map_path(self, path: str) -> Path:
        if path in {"", ".", "/workspace"}:
            return self.workspace
        if path.startswith("/workspace/"):
            return self.workspace / safe_relative(path)
        if path in {"/opt/benchy-harness", "/harness"} or path.startswith("/opt/benchy-harness/"):
            return self.harness_dir / path.split("benchy-harness", 1)[-1].lstrip("/")
        if path.startswith("/"):
            # Keep absolute paths inside the group root, never the host.
            return self.root / "fs" / safe_relative(path)
        return self.workspace / safe_relative(path)

    # -- execution --------------------------------------------------------

    def _base_env(self) -> dict[str, str]:
        # Deliberately constructed, not inherited: no host credentials leak in.
        return {
            "PATH": str(self.bin_dir) + ":" + os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(self.home),
            "TMPDIR": str(self.tmp),
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PIP_TARGET": str(self.root / "pylib"),
            "PIP_DISABLE_PIP_VERSION_CHECK": "1",
            "PYTHONUSERBASE": str(self.root / "usr"),
            "BENCHY_SANDBOX_PYTHON": str(self.root / "pylib"),
            "PYTHONPATH": str(self.root / "pylib"),
            "BENCHY_SANDBOX": self.group_id,
            "BENCHY_RUN_ID": self.run_id,
            "BENCHY_TRIAL_ID": self.trial_id,
        }

    def exec(
        self,
        cmd: str,
        *,
        cwd: str | Path | None = None,
        env: Optional[dict[str, str]] = None,
        timeout: int | None = None,
        on_line: Optional[Callable[[str], None]] = None,
        oom_after_s: Optional[float] = None,
        stdin_closed: bool = True,
    ) -> ExecResult:
        import subprocess
        import threading
        import time

        self._assert_alive()
        workdir = Path(cwd) if cwd is not None else self.workspace
        workdir.mkdir(parents=True, exist_ok=True)
        merged = self._base_env()
        merged.update(env or {})
        limit = timeout or self.timeout_s
        started = time.time()
        killed = {"oom": False, "timeout": False}

        # Use bash builtins for limits rather than preexec_fn: the worker is
        # multi-threaded and preexec_fn is unsafe there. This keeps the same
        # observable limits (memory, pids, files, CPU seconds) without it.
        limits = []
        if self.memory_mb:
            limits.append(f"ulimit -v {int(self.memory_mb) * 1024}")
        limits.append("ulimit -u 256")
        limits.append("ulimit -n 1024")
        limits.append(f"ulimit -t {int(limit) + 5}")
        limited_cmd = "; ".join(limits + [cmd])

        try:
            proc = subprocess.Popen(
                ["/bin/bash", "-lc", limited_cmd],
                cwd=str(workdir),
                env=merged,
                stdin=subprocess.DEVNULL if stdin_closed else None,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                start_new_session=True,
            )
        except OSError as exc:
            raise SandboxError(f"failed to start command: {exc}") from exc

        output: list[str] = []

        def reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                output.append(line)
                self._logs.append(line)
                if on_line is not None:
                    try:
                        on_line(line.rstrip("\n"))
                    except Exception:  # noqa: BLE001 - logging must not kill exec
                        pass

        reader_thread = threading.Thread(target=reader, daemon=True)
        reader_thread.start()

        def killer(delay: float, reason: str) -> None:
            time.sleep(max(0.0, delay))
            if proc.poll() is None:
                killed[reason] = True
                try:
                    os.killpg(os.getpgid(proc.pid), 9)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass

        killers: list[threading.Thread] = []
        if oom_after_s is not None:
            thread = threading.Thread(target=killer, args=(oom_after_s, "oom"), daemon=True)
            thread.start()
            killers.append(thread)

        try:
            proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            killed["timeout"] = True
            try:
                os.killpg(os.getpgid(proc.pid), 9)
            except OSError:
                proc.kill()
            proc.wait(timeout=10)
        reader_thread.join(timeout=5)
        duration = time.time() - started
        text = "".join(output)
        self._stats.exit_code = int(proc.returncode or 0)
        if killed["oom"]:
            self._stats.oom_killed = True
        if killed["oom"]:
            raise SandboxOOM("sandbox killed after memory pressure (OOM)")
        if killed["timeout"]:
            raise SandboxTimeout(f"command exceeded {limit}s")
        return ExecResult(
            exit_code=int(proc.returncode or 0),
            stdout=text,
            stderr="",
            duration_s=duration,
            timed_out=False,
            oom_killed=False,
        )

    # -- files ------------------------------------------------------------

    def put_text(self, path: str, content: str) -> None:
        seed_file(self.workspace, path, content)

    def get_text(self, path: str) -> str:
        target = self.map_path(path)
        if not target.exists():
            raise SandboxError(f"file not found: {path}")
        return target.read_text(encoding="utf-8", errors="replace")

    def exists(self, path: str) -> bool:
        return self.map_path(path).exists()

    def tree_hash(self, path: str | None = None) -> str:
        target = self.map_path(path) if path else self.workspace
        return hash_tree(target)

    def tree_file_hashes(self, path: str | None = None) -> dict[str, str]:
        """Per-file sha256 map for ``path`` (default: the workspace)."""
        target = self.map_path(path) if path else self.workspace
        return snapshot_file_hashes(target)

    def snapshot(self) -> dict[str, str]:
        return snapshot_tree(self.workspace)

    def diff(self) -> str:
        return build_fsdiff(self._baseline, self.snapshot())

    def apply_patch(self, patch: str, *, root: Path | None = None) -> list[str]:
        target = root or self.workspace
        return apply_fsdiff(target, patch)

    def copy_out(self, path: str, host_dir: str | Path) -> list[str]:
        source = self.map_path(path)
        destination = Path(host_dir)
        destination.mkdir(parents=True, exist_ok=True)
        relative = safe_relative(path)
        copied: list[str] = []
        if not source.exists():
            return copied
        if source.is_file():
            target = destination / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, target)
            copied.append(relative)
            return copied
        target_root = destination / relative
        if target_root.exists():
            shutil.rmtree(target_root)
        shutil.copytree(source, target_root)
        for file in sorted(target_root.rglob("*")):
            if file.is_file():
                copied.append(file.relative_to(destination).as_posix())
        return copied

    def stats(self) -> GroupStats:
        return self._stats

    def logs(self, tail: int = 200) -> str:
        return "".join(self._logs[-tail:])

    # -- lifecycle --------------------------------------------------------

    def _assert_alive(self) -> None:
        if self._destroyed:
            raise SandboxDestroyed(f"sandbox group already destroyed: {self.group_id}")

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            shutil.rmtree(self.root, ignore_errors=True)
        except OSError:
            pass
