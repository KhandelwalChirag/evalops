"""SSH execution provider — run benchmark tasks on a remote machine over SSH.

Assumptions, stated plainly:
- The remote machine is reachable via SSH and has `bash`, `git`, `sha256sum`,
  `find`, `sort`, `xargs`, `scp`, and `python3` available.
- The remote user can create directories and run commands in the workdir.
- Every sandbox is a fresh trial directory under the workdir, so trials never
  interfere with each other.
- Resources (cpus/memory_mb) are recorded but not enforced — SSH provides no
  cgroup interface. The node plan still records them for planning.
- Authentication is key-based (no passwords). `BatchMode=yes` is used so the
  provider fails fast instead of hanging on a password prompt.

Configuration is read from environment variables:

- `EVALOPS_SSH_HOST` — hostname or IP (required)
- `EVALOPS_SSH_USER` — SSH username (required)
- `EVALOPS_SSH_PORT` — SSH port (default 22)
- `EVALOPS_SSH_KEY_FILE` — path to private key (optional)
- `EVALOPS_SSH_WORKDIR` — base workdir on the remote (default `/tmp/evalops`)
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

from evalops.core.hashing import sha256_text
from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError


def _run(
    cmd: list[str], timeout: Optional[int] = None, input_text: Optional[str] = None
) -> ExecResult:
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, input=input_text, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"command timed out after {timeout}s: {' '.join(cmd[:3])}…") from exc
    except FileNotFoundError as exc:
        raise SandboxError("command not found on PATH") from exc
    return ExecResult(proc.returncode, proc.stdout, proc.stderr, 0.0)


def _ssh_args(host: str, user: str, port: int, key_file: Optional[str]) -> list[str]:
    """Base ssh argument list (without the command)."""
    args = ["ssh"]
    if key_file:
        args += ["-i", key_file]
    args += [
        "-o", "ConnectTimeout=30",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-p", str(port),
        f"{user}@{host}",
    ]
    return args


def _scp_args(host: str, user: str, port: int, key_file: Optional[str], recursive: bool = False) -> list[str]:
    """Base scp argument list (without source/destination)."""
    args = ["scp"]
    if key_file:
        args += ["-i", key_file]
    args += [
        "-o", "ConnectTimeout=30",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-P", str(port),
    ]
    if recursive:
        args.append("-r")
    return args


def _run_ssh(
    host: str,
    user: str,
    port: int,
    key_file: Optional[str],
    command: str,
    timeout: int = 300,
) -> ExecResult:
    """Run a command over SSH and return ExecResult."""
    started = time.time()
    args = _ssh_args(host, user, port, key_file) + [command]
    try:
        proc = subprocess.run(
            args, capture_output=True, text=True, timeout=timeout, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"SSH command timed out after {timeout}s") from exc
    except FileNotFoundError as exc:
        raise SandboxError("ssh CLI not found on PATH") from exc
    return ExecResult(proc.returncode, proc.stdout, proc.stderr, time.time() - started)


def _parse_fsdiff(patch: str) -> Optional[dict[str, Optional[str]]]:
    """Return the file map of an `fsdiff/1` patch, or None for a git patch."""
    text = (patch or "").strip()
    if not text.startswith("{"):
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or payload.get("format") != "fsdiff/1":
        return None
    changes = payload.get("changes")
    return dict(changes) if isinstance(changes, dict) else None


class SSHSandbox(Sandbox):
    """A single remote trial directory, isolated per trial."""

    def __init__(
        self,
        host: str,
        user: str,
        port: int,
        key_file: Optional[str],
        recipe: Recipe,
        sandbox_id: str,
        workdir: str,
        baseline_commit: str = "",
        has_git: bool = True,
    ):
        self.host = host
        self.user = user
        self.port = port
        self.key_file = key_file
        self.recipe = recipe
        self.sandbox_id = sandbox_id
        # Remote absolute path of this trial's workdir.
        self.workdir = workdir
        self.baseline_commit = baseline_commit
        self.has_git = has_git
        self._destroyed = False

    # -- ssh helpers -----------------------------------------------------------

    def _ssh(self, command: str, timeout: int = 300) -> ExecResult:
        return _run_ssh(self.host, self.user, self.port, self.key_file, command, timeout)

    def _remote(self, path: str) -> str:
        """Resolve a path relative to this sandbox's workdir."""
        if path.startswith("/"):
            return path
        return f"{self.workdir.rstrip('/')}/{path.lstrip('/')}"

    def _quote(self, s: str) -> str:
        return shlex.quote(s)

    # -- Sandbox API ----------------------------------------------------------

    def _assert_alive(self) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")

    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult:
        self._assert_alive()
        started = time.time()
        target = cwd or self.workdir
        full = f"cd {self._quote(target)} && {cmd}"
        return _run_ssh(self.host, self.user, self.port, self.key_file, full, timeout)

    def put_text(self, path: str, content: str) -> None:
        self._assert_alive()
        remote = self._remote(path)
        parent = os.path.dirname(remote) or "/"

        # Ensure parent directory exists.
        mkdir = self._ssh(f"mkdir -p {self._quote(parent)}", timeout=60)
        if mkdir.exit_code != 0:
            raise SandboxError(f"mkdir for {parent} failed: {mkdir.stderr.strip()}")

        # Write content to a local temp file, then scp it up.
        with tempfile.NamedTemporaryFile("w", suffix=".put", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            dest = f"{self.user}@{self.host}:{remote}"
            proc = _run(
                _scp_args(self.host, self.user, self.port, self.key_file) + [tmp_path, dest],
                timeout=120,
            )
            if proc.exit_code != 0:
                raise SandboxError(f"scp put failed: {proc.stderr.strip()}")
        finally:
            os.unlink(tmp_path)

    def get_text(self, path: str) -> str:
        self._assert_alive()
        remote = self._remote(path)
        result = self._ssh(f"cat {self._quote(remote)}", timeout=60)
        if result.exit_code != 0:
            raise SandboxError(f"read failed: {remote}: {result.stderr.strip()}")
        return result.stdout

    def exists(self, path: str) -> bool:
        self._assert_alive()
        remote = self._remote(path)
        result = self._ssh(f"test -e {self._quote(remote)}", timeout=30)
        return result.exit_code == 0

    def tree_hash(self, path: Optional[str] = None) -> str:
        self._assert_alive()
        target = self._remote(path or ".")
        cmd = (
            f"cd {self._quote(self.workdir)} && "
            f"find {self._quote(target)} -type f -not -path '*/.git/*' "
            f"-not -name '*.pyc' -print0 | sort -z | xargs -0 -r sha256sum"
        )
        proc = self._ssh(cmd, timeout=120)
        if proc.exit_code != 0:
            raise SandboxError(f"tree_hash failed: {proc.stderr.strip()}")
        return sha256_text(proc.stdout)

    def has_changes(self) -> bool:
        self._assert_alive()
        if not self.has_git:
            raise SandboxError(
                "cannot check for changes: git is not available on the remote host. "
                "Install git or disable manage_git."
            )
        base = self.baseline_commit or "HEAD"
        cmd = (
            f"cd {self._quote(self.workdir)} && "
            f"git add -A >/dev/null 2>&1 && git diff --cached --name-only {base}"
        )
        proc = self._ssh(cmd, timeout=60)
        if proc.exit_code != 0:
            raise SandboxError(f"git diff failed: {proc.stderr.strip()}")
        return bool(proc.stdout.strip())

    def diff(self) -> str:
        self._assert_alive()
        if not self.has_git:
            raise SandboxError(
                "cannot collect a patch: git is not available on the remote host."
            )
        base = self.baseline_commit or "HEAD"
        cmd = (
            f"cd {self._quote(self.workdir)} && "
            f"git add -A >/dev/null 2>&1 && git diff --cached {base} --no-color"
        )
        proc = self._ssh(cmd, timeout=120)
        if proc.exit_code != 0:
            raise SandboxError(f"git diff failed: {proc.stderr.strip()}")
        return proc.stdout

    def apply_patch(self, patch: str) -> None:
        self._assert_alive()
        fsdiff = _parse_fsdiff(patch)
        if fsdiff is not None:
            for path, content in fsdiff.items():
                if content is None:
                    self.exec(f"rm -f {self._quote(self._remote(path.lstrip('/')))}")
                    continue
                self.put_text(path, content)
            return
        if not self.has_git:
            raise SandboxError("cannot apply a patch: git is not available on the remote host.")
        with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as tmp:
            tmp.write(patch)
            tmp_path = tmp.name
        try:
            remote_patch = "/tmp/evalops.patch"
            dest = f"{self.user}@{self.host}:{remote_patch}"
            proc = _run(
                _scp_args(self.host, self.user, self.port, self.key_file) + [tmp_path, dest],
                timeout=120,
            )
            if proc.exit_code != 0:
                raise SandboxError(f"scp patch failed: {proc.stderr.strip()}")
            proc = self._ssh(
                f"cd {self._quote(self.workdir)} && "
                f"git apply --whitespace=nowarn {self._quote(remote_patch)}",
                timeout=120,
            )
            if proc.exit_code != 0:
                raise SandboxError(f"git apply failed: {proc.stderr.strip()}")
        finally:
            os.unlink(tmp_path)
            self._ssh(f"rm -f {self._quote(remote_patch)}", timeout=30)

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        self._assert_alive()
        dest = Path(host_dir)
        dest.mkdir(parents=True, exist_ok=True)
        clean = path.rstrip("/") or "/"
        if clean == "/":
            target = dest
        else:
            target = dest / clean.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_dir():
                import shutil
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()

        remote_src = f"{self.user}@{self.host}:{self._remote(clean)}"
        proc = _run(
            _scp_args(self.host, self.user, self.port, self.key_file, recursive=True)
            + [remote_src, str(target.parent if clean != "/" else target)],
            timeout=600,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"scp copy-out failed for {path}: {proc.stderr.strip()}")

        if target.is_file():
            return [target.relative_to(dest).as_posix()]
        if not target.exists():
            return []
        return [p.relative_to(dest).as_posix() for p in sorted(target.rglob("*")) if p.is_file()]

    def copy_in(self, path: str, host_path: str) -> None:
        self._assert_alive()
        src = Path(host_path)
        if not src.exists():
            raise SandboxError(f"staged artifact missing on host: {host_path}")
        remote_parent = self._remote(os.path.dirname(path.rstrip("/")) or "/")
        mkdir = self._ssh(f"mkdir -p {self._quote(remote_parent)}", timeout=60)
        if mkdir.exit_code != 0:
            raise SandboxError(f"remote parent dir creation failed: {mkdir.stderr.strip()}")
        remote_dest = f"{self.user}@{self.host}:{self._remote(path.rstrip('/'))}"
        src_arg = str(src) + ("/" if src.is_dir() else "")
        proc = _run(
            _scp_args(self.host, self.user, self.port, self.key_file, recursive=True)
            + [src_arg, remote_dest],
            timeout=600,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"scp copy-in failed for {path}: {proc.stderr.strip()}")

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        # Best-effort cleanup of the trial directory on the remote host.
        self._ssh(f"rm -rf {self._quote(self.workdir)}", timeout=60)


class SSHProvider(ExecutionProvider):
    name = "ssh"

    def __init__(
        self,
        host: Optional[str] = None,
        user: Optional[str] = None,
        port: Optional[int] = None,
        key_file: Optional[str] = None,
        workdir: Optional[str] = None,
    ):
        self.host = host or os.environ.get("EVALOPS_SSH_HOST", "")
        self.user = user or os.environ.get("EVALOPS_SSH_USER", "")
        self.port = int(port or os.environ.get("EVALOPS_SSH_PORT", "22"))
        self.key_file = key_file or os.environ.get("EVALOPS_SSH_KEY_FILE", None)
        self.workdir = workdir or os.environ.get("EVALOPS_SSH_WORKDIR", "/tmp/evalops")

    def startup_check(self) -> Optional[str]:
        if not self.host:
            return "EVALOPS_SSH_HOST is not set"
        if not self.user:
            return "EVALOPS_SSH_USER is not set"
        try:
            proc = _run_ssh(self.host, self.user, self.port, self.key_file, "echo ssh-ok", timeout=30)
        except SandboxError as exc:
            return str(exc)
        if proc.exit_code != 0:
            return f"SSH unreachable: {proc.stderr.strip()}"
        if "ssh-ok" not in proc.stdout:
            return f"SSH check failed: unexpected output {proc.stdout!r}"
        # Verify core tools exist on the remote.
        for tool in ("bash", "git", "sha256sum", "find", "sort", "xargs"):
            check = _run_ssh(
                self.host, self.user, self.port, self.key_file,
                f"command -v {tool}", timeout=30,
            )
            if not check.ok:
                return f"remote missing tool '{tool}': {check.stderr.strip()}"
        return None

    def create(
        self,
        recipe: Recipe,
        purpose: str,
        *,
        run_id: str = "",
        trial_id: str = "",
    ) -> SSHSandbox:
        sandbox_id = f"evalops-{purpose}-{uuid.uuid4().hex[:10]}"
        # Each trial gets its own directory under the workdir for isolation.
        trial_workdir = f"{self.workdir.rstrip('/')}/{sandbox_id}"

        sandbox = SSHSandbox(
            host=self.host,
            user=self.user,
            port=self.port,
            key_file=self.key_file,
            recipe=recipe,
            sandbox_id=sandbox_id,
            workdir=trial_workdir,
        )
        try:
            # Create the workdir.
            mkdir = sandbox._ssh(f"mkdir -p {sandbox._quote(trial_workdir)}", timeout=60)
            if mkdir.exit_code != 0:
                raise SandboxError(f"workdir creation failed: {mkdir.stderr.strip()}")

            # Seed files.
            for path, content in sorted(recipe.seed_files.items()):
                sandbox.put_text(path, content)

            # Run setup steps.
            for step in recipe.setup:
                result = sandbox.exec(step, timeout=recipe.timeout_seconds)
                if not result.ok:
                    raise SandboxError(
                        f"setup step failed ({result.exit_code}): {step}\n{result.combined_output()[:2000]}"
                    )

            # Git baseline.
            if recipe.manage_git:
                sandbox.baseline_commit = self._try_git_baseline(sandbox, recipe)
                sandbox.has_git = bool(sandbox.baseline_commit)
            else:
                sandbox.has_git = False
        except SandboxError:
            sandbox.destroy()
            raise
        return sandbox

    def _try_git_baseline(self, sandbox: SSHSandbox, recipe: Recipe) -> str:
        """End provisioning with a committed baseline on the remote host."""
        check = sandbox.exec("command -v git", timeout=30)
        if not check.ok:
            return ""
        wd = sandbox._quote(recipe.workdir)
        script = (
            f"git config --global --add safe.directory {wd} >/dev/null 2>&1 || true; "
            f"git -C {wd} rev-parse --git-dir >/dev/null 2>&1 || git -C {wd} init -q; "
            f"git -C {wd} add -A; "
            f"git -C {wd} -c user.email=evalops@local -c user.name=evalops "
            f"commit -q -m evalops-baseline --allow-empty && "
            f"git -C {wd} rev-parse HEAD"
        )
        result = sandbox.exec(script, timeout=300)
        if not result.ok:
            raise SandboxError(f"baseline commit failed: {result.combined_output()[:1000]}")
        return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
