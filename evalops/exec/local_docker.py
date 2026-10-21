"""Docker execution provider (CLI-based, no SDK dependency).

Assumptions, stated plainly:
- Docker is installed and the daemon is reachable.
- Task images contain `bash` and `git` (required for diff/apply of the
  workspace patch). Multi-container compose-based tasks need a richer provider;
  this one targets single-container tasks (like the design doc's spike).
- Snapshots are not used in v0; every sandbox is fresh (design doc §3 D2).

The workspace diff is produced with `git add -A && git diff --cached <baseline>`,
where `<baseline>` is the commit created at the end of provisioning. Diffing
against the baseline rather than HEAD is deliberate: agents are allowed to run
`git commit`, and their work must not vanish from the patch because of it. The
workdir must be a git repository.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from pathlib import Path
from typing import Optional

from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError


def _run(cmd: list[str], timeout: Optional[int] = None, input_text: Optional[str] = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            cmd, capture_output=True, text=True, timeout=timeout, input=input_text, check=False
        )
    except subprocess.TimeoutExpired as exc:
        raise SandboxError(f"command timed out after {timeout}s: {' '.join(cmd[:3])}…") from exc
    except FileNotFoundError as exc:
        raise SandboxError("docker CLI not found on PATH") from exc


def _parse_fsdiff(patch: str) -> Optional[dict[str, Optional[str]]]:
    """Return the file map of an `fsdiff/1` patch, or None for a git patch.

    One patch format for every provider: a local task's gold file works on the
    fake provider and on Docker alike.
    """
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


class DockerSandbox(Sandbox):
    def __init__(
        self,
        container_id: str,
        recipe: Recipe,
        sandbox_id: str,
        has_git: bool = True,
        baseline_commit: str = "",
    ):
        self.container_id = container_id
        self.recipe = recipe
        self.sandbox_id = sandbox_id
        self.has_git = has_git
        # Commit produced at the end of provisioning. Diffing against it (not
        # HEAD) keeps an agent's own commits visible: a harness that runs
        # `git commit` would otherwise look like it produced no work at all.
        self.baseline_commit = baseline_commit
        self._destroyed = False

    def _require_git(self, operation: str) -> None:
        if not self.has_git:
            raise SandboxError(
                f"cannot {operation}: git is not available in this image. "
                f"Patch collection/application requires git — add it to the setup steps "
                f"or use an image that ships it."
            )

    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult:
        self._assert_alive()
        started = time.time()
        workdir = cwd or self.recipe.workdir
        full = f"cd {workdir} && {cmd}"
        try:
            proc = subprocess.run(
                ["docker", "exec", self.container_id, "bash", "-lc", full],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            # Kills the exec client; the in-container process may linger.
            # Acceptable for v0 (documented); snapshots/cleanup land later.
            return ExecResult(124, "", f"timeout after {timeout}s", time.time() - started, timed_out=True)
        return ExecResult(proc.returncode, proc.stdout, proc.stderr, time.time() - started)

    def put_text(self, path: str, content: str) -> None:
        self._assert_alive()
        remote = path if path.startswith("/") else f"{self.recipe.workdir}/{path}"
        parent = os.path.dirname(remote) or "/"
        mkdir = _run(["docker", "exec", self.container_id, "mkdir", "-p", parent], timeout=60)
        if mkdir.returncode != 0:
            raise SandboxError(f"mkdir for {parent} failed: {mkdir.stderr.strip()}")
        with tempfile.NamedTemporaryFile("w", suffix=".put", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            proc = _run(["docker", "cp", tmp_path, f"{self.container_id}:{remote}"])
            if proc.returncode != 0:
                raise SandboxError(f"docker cp failed: {proc.stderr.strip()}")
        finally:
            os.unlink(tmp_path)

    def get_text(self, path: str) -> str:
        self._assert_alive()
        remote = path if path.startswith("/") else f"{self.recipe.workdir}/{path}"
        proc = _run(["docker", "exec", self.container_id, "cat", remote])
        if proc.returncode != 0:
            raise SandboxError(f"read failed: {remote}: {proc.stderr.strip()}")
        return proc.stdout

    def exists(self, path: str) -> bool:
        self._assert_alive()
        remote = path if path.startswith("/") else f"{self.recipe.workdir}/{path}"
        proc = _run(["docker", "exec", self.container_id, "test", "-e", remote])
        return proc.returncode == 0

    def tree_hash(self, path: Optional[str] = None) -> str:
        self._assert_alive()
        target = path or "."
        cmd = (
            f"cd {self.recipe.workdir} && find {target} -type f -not -path '*/.git/*' "
            f"-not -name '*.pyc' -print0 | sort -z | xargs -0 -r sha256sum"
        )
        proc = _run(["docker", "exec", self.container_id, "bash", "-lc", cmd], timeout=120)
        if proc.returncode != 0:
            raise SandboxError(f"tree_hash failed: {proc.stderr.strip()}")
        from evalops.core.hashing import sha256_text

        return sha256_text(proc.stdout)

    def has_changes(self) -> bool:
        self._assert_alive()
        self._require_git("check for changes")
        base = self.baseline_commit or "HEAD"
        cmd = f"git add -A >/dev/null 2>&1 && git diff --cached --name-only {base}"
        proc = _run(["docker", "exec", self.container_id, "bash", "-lc", f"cd {self.recipe.workdir} && {cmd}"], timeout=60)
        if proc.returncode != 0:
            raise SandboxError(f"git diff failed: {proc.stderr.strip()}")
        return bool(proc.stdout.strip())

    def diff(self) -> str:
        self._assert_alive()
        self._require_git("collect a patch")
        base = self.baseline_commit or "HEAD"
        cmd = f"git add -A >/dev/null 2>&1 && git diff --cached {base} --no-color"
        proc = _run(["docker", "exec", self.container_id, "bash", "-lc", f"cd {self.recipe.workdir} && {cmd}"], timeout=120)
        if proc.returncode != 0:
            raise SandboxError(f"git diff failed (is the workdir a git repo?): {proc.stderr.strip()}")
        return proc.stdout

    def apply_patch(self, patch: str) -> None:
        self._assert_alive()
        fsdiff = _parse_fsdiff(patch)
        if fsdiff is not None:
            # The platform's own patch format (a JSON tree diff) must apply
            # wherever the fake provider applies it, or a local task's gold
            # works offline and breaks on Docker. It needs no git at all.
            for path, content in fsdiff.items():
                if content is None:
                    self.exec(f"rm -f {shlex.quote(self.recipe.workdir + '/' + path.lstrip('/'))}")
                    continue
                self.put_text(path, content)
            return
        self._require_git("apply a patch")
        with tempfile.NamedTemporaryFile("w", suffix=".patch", delete=False) as tmp:
            tmp.write(patch)
            tmp_path = tmp.name
        try:
            copied = _run(["docker", "cp", tmp_path, f"{self.container_id}:/tmp/evalops.patch"])
            if copied.returncode != 0:
                raise SandboxError(f"docker cp patch failed: {copied.stderr.strip()}")
            proc = _run(
                ["docker", "exec", self.container_id, "bash", "-lc",
                 f"cd {self.recipe.workdir} && git apply --whitespace=nowarn /tmp/evalops.patch"],
                timeout=120,
            )
            if proc.returncode != 0:
                raise SandboxError(f"git apply failed: {proc.stderr.strip()}")
        finally:
            os.unlink(tmp_path)

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        """Copy a declared path out, preserving its absolute path under host_dir.

        `docker cp` stages a copy under the *basename* when the destination
        exists, which silently broke nested artifact paths
        (`/app/app`, `/app/drift_monitor`): the caller looks for
        `<host_dir>/<declared path>` and found nothing. Copying to a
        non-existent destination makes the layout explicit.
        """
        self._assert_alive()
        dest = Path(host_dir)
        dest.mkdir(parents=True, exist_ok=True)
        clean = path.rstrip("/") or "/"
        if clean == "/":
            proc = _run(["docker", "cp", f"{self.container_id}:/.", str(dest)], timeout=600)
            target = dest
        else:
            target = dest / clean.lstrip("/")
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.is_dir():
                shutil.rmtree(target)
            elif target.exists():
                target.unlink()
            proc = _run(["docker", "cp", f"{self.container_id}:{clean}", str(target)], timeout=600)
        if proc.returncode != 0:
            raise SandboxError(f"docker cp out failed for {path}: {proc.stderr.strip()}")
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
        parent = os.path.dirname(path.rstrip("/")) or "/"
        mkdir = _run(["docker", "exec", self.container_id, "mkdir", "-p", parent], timeout=60)
        if mkdir.returncode != 0:
            raise SandboxError(f"verifier parent dir creation failed: {mkdir.stderr.strip()}")
        if src.is_dir():
            proc = _run(["docker", "cp", str(src) + "/.", f"{self.container_id}:{path.rstrip('/')}"], timeout=600)
        else:
            proc = _run(["docker", "cp", str(src), f"{self.container_id}:{parent}/"], timeout=600)
        if proc.returncode != 0:
            raise SandboxError(f"docker cp in failed for {path}: {proc.stderr.strip()}")

    def _assert_alive(self) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        _run(["docker", "rm", "-f", self.container_id])


class DockerProvider(ExecutionProvider):
    name = "docker"

    def startup_check(self) -> Optional[str]:
        try:
            proc = _run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=30)
        except SandboxError as exc:
            return str(exc)
        if proc.returncode != 0:
            return f"docker daemon unreachable: {proc.stderr.strip()}"
        return None

    def create(self, recipe: Recipe, purpose: str) -> DockerSandbox:
        sandbox_id = f"evalops-{purpose}-{uuid.uuid4().hex[:10]}"
        image = self._ensure_image(recipe)
        run_cmd = ["docker", "run", "-d", "--name", sandbox_id]
        resources = recipe.resources or {}
        if resources.get("cpus"):
            run_cmd += ["--cpus", str(resources["cpus"])]
        if resources.get("memory_mb"):
            run_cmd += ["--memory", f"{int(resources['memory_mb'])}m"]
        if not recipe.network:
            run_cmd += ["--network", "none"]
        else:
            # Let the container reach a gateway bound on the host.
            run_cmd += ["--add-host", "host.docker.internal:host-gateway"]
        run_cmd += [image, "sleep", "infinity"]

        proc = _run(run_cmd, timeout=300)
        if proc.returncode != 0:
            raise SandboxError(f"container start failed: {proc.stderr.strip()}")
        container_id = proc.stdout.strip()

        sandbox = DockerSandbox(container_id, recipe, sandbox_id)
        try:
            # Raw exec: sandbox.exec() wraps commands with `cd workdir`, which
            # cannot work before the directory exists.
            mkdir = _run(["docker", "exec", container_id, "mkdir", "-p", recipe.workdir], timeout=60)
            if mkdir.returncode != 0:
                raise SandboxError(f"workdir creation failed: {mkdir.stderr.strip()}")
            for path, content in sorted(recipe.seed_files.items()):
                sandbox.put_text(path, content)
            for step in recipe.setup:
                result = sandbox.exec(step, timeout=recipe.timeout_seconds)
                if not result.ok:
                    raise SandboxError(
                        f"setup step failed ({result.exit_code}): {step}\n{result.combined_output()[:2000]}"
                    )
            if recipe.manage_git:
                sandbox.baseline_commit = self._try_git_baseline(sandbox, recipe)
                sandbox.has_git = bool(sandbox.baseline_commit)
            else:
                sandbox.has_git = False
        except SandboxError:
            sandbox.destroy()
            raise
        return sandbox

    @staticmethod
    def _image_exists(tag: str) -> bool:
        proc = _run(["docker", "image", "inspect", tag], timeout=30)
        return proc.returncode == 0

    def _ensure_image(self, recipe: Recipe) -> str:
        """Resolve the image for a recipe, building it when the recipe carries
        a Dockerfile. Builds are cached by `image_tag` (content-addressed by the
        loader), so a benchmark's image is built once, not per trial."""
        if not (recipe.build_context and recipe.dockerfile):
            return recipe.base_image

        tag = recipe.image_tag or f"evalops-task-{recipe.hash()[:16]}"
        if self._image_exists(tag):
            return tag
        proc = _run(
            ["docker", "build", "-t", tag, "-f", recipe.dockerfile, recipe.build_context],
            timeout=3600,
        )
        if proc.returncode != 0:
            raise SandboxError(
                f"image build failed for {recipe.recipe_id}: "
                f"{(proc.stderr or proc.stdout)[-3000:]}"
            )
        return tag

    @staticmethod
    def _try_git_baseline(sandbox: DockerSandbox, recipe: Recipe) -> str:
        """Best-effort: end provisioning with a committed baseline.

        Returns the baseline commit SHA (empty when the image has no git).
        Diff/has_changes/apply all operate against this commit — never against
        HEAD, which the agent may move by committing its own work.

        If the image has no git, we do NOT fail provisioning (health gates like
        the reproducibility check don't need git) — instead the patch operations
        fail later with a clear message, and trials get classified as infra
        failures rather than producing wrong patches.
        """
        check = sandbox.exec("command -v git", timeout=30)
        if not check.ok:
            return ""
        script = (
            f"git config --global --add safe.directory {recipe.workdir} >/dev/null 2>&1 || true; "
            f"git -C {recipe.workdir} rev-parse --git-dir >/dev/null 2>&1 || git -C {recipe.workdir} init -q; "
            f"git -C {recipe.workdir} add -A; "
            f"git -C {recipe.workdir} -c user.email=evalops@local -c user.name=evalops "
            f"commit -q -m evalops-baseline --allow-empty && "
            f"git -C {recipe.workdir} rev-parse HEAD"
        )
        result = sandbox.exec(script, timeout=300)
        if not result.ok:
            raise SandboxError(f"baseline commit failed: {result.combined_output()[:1000]}")
        return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
