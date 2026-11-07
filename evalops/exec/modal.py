"""Modal execution provider — the first cloud sandbox provider (07 §8, 14 §5).

Behind the same ``ExecutionProvider`` contract as local Docker and SSH. A
trial still gets one fresh sandbox; the verifier gets a separate one; every
container/sandbox carries ``benchy.managed``-style labels (as Modal env)
for orphan reconciliation.

Configuration (all optional extras — no hard dependency on the Modal SDK):

- ``MODAL_TOKEN_ID`` / ``MODAL_TOKEN_SECRET`` — Modal credentials.
- ``MODAL_APP_NAME`` — Modal app name (default ``evalops``).
- ``MODAL_CPU`` / ``MODAL_MEMORY`` / ``MODAL_EPHEMERAL_DISK`` — sandbox sizing.

Without the SDK or credentials the provider fails loudly
(``startup_check`` returns the reason, ``create`` raises ``SandboxError``).
It never pretends to be ready. Tests inject a ``transport_factory`` that
returns a fake sandbox so the conformance suite can run offline; live
tests skip cleanly without credentials.

Known gaps (honest, not hidden):

- Modal images are not arbitrary Docker images. ``python:*`` recipes map to
  a Debian image with Python installed; Dockerfiles / custom base images
  are not supported and fail loudly from ``create``.
- The model gateway runs on the controller host. A remote Modal sandbox
  cannot reach a loopback gateway; runs need a publicly reachable gateway
  (``BENCHY_PUBLIC_URL``) or an in-sandbox direct model call. The provider
  records this in its security profile instead of silently breaking.
- Binary files: ``copy_out`` base64-encodes every file, so bytes survive,
  but very large artifacts are slow. Small evidence files are fine.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Optional

from evalops.core.hashing import sha256_text
from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError

MODAL_TOKEN_ID = "MODAL_TOKEN_ID"
MODAL_TOKEN_SECRET = "MODAL_TOKEN_SECRET"
MODAL_APP_NAME = "MODAL_APP_NAME"

_UNSUPPORTED_IMAGE_REASON = (
    "modal: custom Docker images / Dockerfiles are not supported by the Modal "
    "adapter (Modal images are built from modal.Image, not docker build). "
    "Use a python:* base image, or run this task on the local Docker / SSH provider."
)


def modal_credentials() -> tuple[str, str]:
    return os.environ.get(MODAL_TOKEN_ID, ""), os.environ.get(MODAL_TOKEN_SECRET, "")


def modal_credentials_present() -> bool:
    token_id, token_secret = modal_credentials()
    return bool(token_id and token_secret)


def import_modal() -> Any | None:
    """Return the modal SDK module, or None when it is not installed."""
    try:
        import modal  # type: ignore[import-not-found]

        return modal
    except ImportError:
        return None


def modal_ready_reason() -> str:
    """Why Modal is not usable right now, or '' when it is ready to try."""
    if import_modal() is None:
        return (
            "modal: the Modal SDK is not installed (optional extra). Install it "
            "with `pip install modal` and set MODAL_TOKEN_ID / MODAL_TOKEN_SECRET."
        )
    if not modal_credentials_present():
        return (
            "modal: MODAL_TOKEN_ID and MODAL_TOKEN_SECRET are not set "
            "(Modal API credentials). Without them the provider cannot create sandboxes."
        )
    return ""


def _parse_fsdiff(patch: str) -> Optional[dict[str, Optional[str]]]:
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


# ---------------------------------------------------------------------------
# Real Modal sandbox (exec-transport over modal.Sandbox)
# ---------------------------------------------------------------------------


class _RealModalSandbox(Sandbox):
    """A Modal sandbox driven entirely through ``sandbox.exec``.

    File transfer uses base64 + shell redirection so the transport needs no
    Modal filesystem API (which drifts between SDK versions). Everything is
    a shell command, which is exactly what the provider owns.
    """

    def __init__(self, modal_sandbox: Any, recipe: Recipe, sandbox_id: str,
                 workdir: str, purpose: str, run_id: str = "", trial_id: str = ""):
        self._remote = modal_sandbox
        self.recipe = recipe
        self.sandbox_id = sandbox_id
        self.workdir = workdir
        self.purpose = purpose
        self.run_id = run_id
        self.trial_id = trial_id
        self.baseline_commit = ""
        self.has_git = True
        self._destroyed = False

    # -- transport -------------------------------------------------------------

    def _assert_alive(self) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")

    def _exec(self, cmd: str, timeout: int = 300) -> ExecResult:
        self._assert_alive()
        started = time.time()
        try:
            completed = self._remote.exec(cmd, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 - surface transport faults honestly
            raise SandboxError(f"modal exec failed: {type(exc).__name__}: {exc}") from exc
        returncode = getattr(completed, "returncode", None)
        if returncode is None:
            try:
                returncode = completed.returncode  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                returncode = 0
        stdout = getattr(completed, "stdout", "") or ""
        stderr = getattr(completed, "stderr", "") or ""
        if callable(stdout):
            stdout = stdout()  # some SDK versions expose callables
        if callable(stderr):
            stderr = stderr()
        return ExecResult(int(returncode), str(stdout), str(stderr), time.time() - started)

    def _remote_path(self, path: str) -> str:
        if path.startswith("/"):
            return path
        return f"{self.workdir.rstrip('/')}/{path.lstrip('/')}"

    def _require_git(self, operation: str) -> None:
        if not self.has_git:
            raise SandboxError(
                f"cannot {operation}: git is not available in the Modal image. "
                "Patch collection/application requires git."
            )

    # -- Sandbox API -------------------------------------------------------------

    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult:
        self._assert_alive()
        target = cwd or self.workdir
        return self._exec(f"cd {shlex.quote(target)} && {cmd}", timeout=timeout)

    def put_text(self, path: str, content: str) -> None:
        self._assert_alive()
        remote = self._remote_path(path)
        parent = os.path.dirname(remote) or "/"
        mkdir = self._exec(f"mkdir -p {shlex.quote(parent)}", timeout=60)
        if mkdir.exit_code != 0:
            raise SandboxError(f"mkdir for {parent} failed: {mkdir.stderr.strip()}")
        encoded = base64.b64encode(content.encode("utf-8")).decode("ascii")
        write = self._exec(
            f"echo {shlex.quote(encoded)} | base64 -d > {shlex.quote(remote)}", timeout=120
        )
        if write.exit_code != 0:
            raise SandboxError(f"write to {remote} failed: {write.stderr.strip()}")

    def get_text(self, path: str) -> str:
        self._assert_alive()
        remote = self._remote_path(path)
        result = self._exec(f"cat {shlex.quote(remote)}", timeout=60)
        if result.exit_code != 0:
            raise SandboxError(f"read failed: {remote}: {result.stderr.strip()}")
        return result.stdout

    def exists(self, path: str) -> bool:
        self._assert_alive()
        remote = self._remote_path(path)
        return self._exec(f"test -e {shlex.quote(remote)}", timeout=30).exit_code == 0

    def tree_hash(self, path: Optional[str] = None) -> str:
        self._assert_alive()
        target = self._remote_path(path or ".")
        proc = self._exec(
            f"find {shlex.quote(target)} -type f -not -path '*/.git/*' "
            f"-not -name '*.pyc' -print0 | sort -z | xargs -0 -r sha256sum",
            timeout=120,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"tree_hash failed: {proc.stderr.strip()}")
        return sha256_text(proc.stdout)

    def has_changes(self) -> bool:
        self._assert_alive()
        self._require_git("check for changes")
        base = self.baseline_commit or "HEAD"
        proc = self._exec(
            f"cd {shlex.quote(self.workdir)} && git add -A >/dev/null 2>&1 && "
            f"git diff --cached --name-only {base}",
            timeout=60,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"git diff failed: {proc.stderr.strip()}")
        return bool(proc.stdout.strip())

    def diff(self) -> str:
        self._assert_alive()
        self._require_git("collect a patch")
        base = self.baseline_commit or "HEAD"
        proc = self._exec(
            f"cd {shlex.quote(self.workdir)} && git add -A >/dev/null 2>&1 && "
            f"git diff --cached {base} --no-color",
            timeout=120,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"git diff failed: {proc.stderr.strip()}")
        return proc.stdout

    def apply_patch(self, patch: str) -> None:
        self._assert_alive()
        fsdiff = _parse_fsdiff(patch)
        if fsdiff is not None:
            for path, content in fsdiff.items():
                if content is None:
                    self._exec(f"rm -f {shlex.quote(self._remote_path(path.lstrip('/')))}",
                               timeout=30)
                    continue
                self.put_text(path, content)
            return
        self._require_git("apply a patch")
        encoded = base64.b64encode(patch.encode("utf-8")).decode("ascii")
        self._exec(f"echo {shlex.quote(encoded)} | base64 -d > /tmp/evalops.patch", timeout=60)
        proc = self._exec(
            f"cd {shlex.quote(self.workdir)} && git apply --whitespace=nowarn /tmp/evalops.patch",
            timeout=120,
        )
        if proc.exit_code != 0:
            raise SandboxError(f"git apply failed: {proc.stderr.strip()}")
        self._exec("rm -f /tmp/evalops.patch", timeout=30)

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        self._assert_alive()
        dest = Path(host_dir)
        dest.mkdir(parents=True, exist_ok=True)
        clean = path.rstrip("/") or "/"
        remote_src = self._remote_path(clean) if clean != "/" else self.workdir
        listing = self._exec(
            f"find {shlex.quote(remote_src)} -type f -print", timeout=120
        )
        if listing.exit_code != 0:
            raise SandboxError(f"copy-out list failed for {path}: {listing.stderr.strip()}")
        copied: list[str] = []
        for line in listing.stdout.splitlines():
            remote_file = line.strip()
            if not remote_file:
                continue
            rel = remote_file.lstrip("/")
            # Mirror the declared path under the staging root (07 conformance).
            if clean != "/" and remote_file.startswith(remote_src.rstrip("/")):
                suffix = remote_file[len(remote_src.rstrip("/")):].lstrip("/")
                rel = (clean.lstrip("/") + "/" + suffix).strip("/")
            read = self._exec(f"base64 {shlex.quote(remote_file)}", timeout=120)
            if read.exit_code != 0:
                raise SandboxError(f"copy-out read failed for {remote_file}")
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(base64.b64decode(read.stdout.strip()))
            copied.append(target.relative_to(dest).as_posix())
        return sorted(copied)

    def copy_in(self, path: str, host_path: str) -> None:
        self._assert_alive()
        src = Path(host_path)
        if not src.exists():
            raise SandboxError(f"staged artifact missing on host: {host_path}")
        remote_dest = self._remote_path(path.rstrip("/"))
        parent = os.path.dirname(remote_dest) or "/"
        self._exec(f"mkdir -p {shlex.quote(parent)}", timeout=60)
        if src.is_file():
            encoded = base64.b64encode(src.read_bytes()).decode("ascii")
            proc = self._exec(
                f"echo {shlex.quote(encoded)} | base64 -d > {shlex.quote(remote_dest)}",
                timeout=300,
            )
            if proc.exit_code != 0:
                raise SandboxError(f"copy-in failed for {path}: {proc.stderr.strip()}")
            return
        for file in sorted(src.rglob("*")):
            if not file.is_file():
                continue
            rel = file.relative_to(src).as_posix()
            target = f"{remote_dest.rstrip('/')}/{rel}"
            tparent = os.path.dirname(target) or "/"
            self._exec(f"mkdir -p {shlex.quote(tparent)}", timeout=60)
            encoded = base64.b64encode(file.read_bytes()).decode("ascii")
            proc = self._exec(
                f"echo {shlex.quote(encoded)} | base64 -d > {shlex.quote(target)}",
                timeout=300,
            )
            if proc.exit_code != 0:
                raise SandboxError(f"copy-in failed for {target}: {proc.stderr.strip()}")

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self._remote.terminate()
        except Exception:  # noqa: BLE001 - destroy is best-effort but final
            pass


# ---------------------------------------------------------------------------
# Provider
# ---------------------------------------------------------------------------


class ModalSandbox(Sandbox):
    """Wrapper adding lifecycle guarantees around any Modal-backed sandbox."""

    def __init__(self, inner: Sandbox):
        self._inner = inner
        self.sandbox_id = inner.sandbox_id
        self._destroyed = False

    def __getattr__(self, name: str) -> Any:
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._inner, name)

    def exec(self, cmd: str, timeout: int = 300, cwd: Optional[str] = None) -> ExecResult:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.exec(cmd, timeout=timeout, cwd=cwd)

    def put_text(self, path: str, content: str) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        self._inner.put_text(path, content)

    def get_text(self, path: str) -> str:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.get_text(path)

    def exists(self, path: str) -> bool:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.exists(path)

    def tree_hash(self, path: Optional[str] = None) -> str:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.tree_hash(path)

    def diff(self) -> str:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.diff()

    def has_changes(self) -> bool:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.has_changes()

    def apply_patch(self, patch: str) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        self._inner.apply_patch(patch)

    def copy_out(self, path: str, host_dir: str) -> list[str]:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        return self._inner.copy_out(path, host_dir)

    def copy_in(self, path: str, host_path: str) -> None:
        if self._destroyed:
            raise SandboxError(f"sandbox already destroyed: {self.sandbox_id}")
        self._inner.copy_in(path, host_path)

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self._inner.destroy()


class ModalProvider(ExecutionProvider):
    name = "modal"
    supported = True

    def __init__(
        self,
        app_name: str | None = None,
        *,
        transport_factory: Callable[..., Sandbox] | None = None,
    ):
        self.app_name = app_name or os.environ.get(MODAL_APP_NAME, "evalops")
        self.transport_factory = transport_factory

    # -- metadata -------------------------------------------------------------

    def security_profile(self) -> dict[str, Any]:
        """Declared isolation profile (07 §8). Honest about the gateway gap."""
        return {
            "provider": "modal",
            "isolation": "modal ephemeral sandbox, one per trial",
            "hard_boundary": True,
            "host_mounts": False,
            "docker_socket": False,
            "non_root": False,
            "network": "allow_internet_access follows recipe.network",
            "labels": ["benchy.managed", "benchy.run", "benchy.trial", "benchy.purpose"],
            "gateway_note": (
                "Modal sandboxes cannot reach a loopback gateway; runs need "
                "BENCHY_PUBLIC_URL or direct model calls from the sandbox."
            ),
        }

    def gateway_bind_host(self) -> str:
        return "127.0.0.1"

    def startup_check(self) -> Optional[str]:
        if self.transport_factory is not None:
            return None  # injected transport (offline tests): ready by construction
        reason = modal_ready_reason()
        if reason:
            return reason
        # Credentials + SDK present are necessary; reachability is proven by
        # the first create. Never claim green without actually trying.
        return None

    def reconcile(self, run_id: str) -> int:
        """Terminate Modal sandboxes labelled for this run (best-effort).

        The Modal SDK's listing API drifts between versions; when it cannot
        be used the count is 0 and the reason is recorded by the caller.
        Orphans never affect scores — they are the trial's sandbox.
        """
        if self.transport_factory is not None:
            return 0
        modal = import_modal()
        if modal is None:
            return 0
        if not modal_credentials_present():
            return 0
        try:
            app = modal.App.lookup(self.app_name, create_if_missing=False)
            sandboxes = modal.Sandbox.list(app)  # type: ignore[attr-defined]
            removed = 0
            for sandbox in sandboxes:
                try:
                    env = getattr(sandbox, "env", {}) or {}
                    if env.get("BENCHY_RUN") == run_id:
                        sandbox.terminate()
                        removed += 1
                except Exception:  # noqa: BLE001
                    pass
            return removed
        except Exception:  # noqa: BLE001 - reconcile is best-effort, never fatal
            return 0

    # -- provisioning -------------------------------------------------------------


    def create(
        self,
        recipe: Recipe,
        purpose: str,
        *,
        run_id: str = "",
        trial_id: str = "",
    ) -> Sandbox:
        if self.transport_factory is not None:
            inner = self.transport_factory(recipe, purpose, run_id=run_id, trial_id=trial_id)
            return ModalSandbox(inner)
        reason = modal_ready_reason()
        if reason:
            raise SandboxError(reason)
        if recipe.build_context or recipe.dockerfile:
            raise SandboxError(_UNSUPPORTED_IMAGE_REASON)
        modal = import_modal()
        if modal is None:  # pragma: no cover - guarded by modal_ready_reason
            raise SandboxError(modal_ready_reason())
        if not str(recipe.base_image or "").lower().startswith(("python:", "python")):
            raise SandboxError(
                f"modal: base image {recipe.base_image!r} is not supported by the Modal "
                "adapter (only python:* maps to a Modal image). Use local Docker / SSH "
                "for other images."
            )
        sandbox_id = f"benchy-modal-{purpose}-{uuid.uuid4().hex[:10]}"
        workdir = recipe.workdir or "/workspace"
        image = self._image_for(modal, recipe)
        app = modal.App.lookup(self.app_name, create_if_missing=True)
        resources = recipe.resources or {}
        cpu = float(resources.get("cpus") or os.environ.get("MODAL_CPU") or 1.0)
        memory = int(resources.get("memory_mb") or os.environ.get("MODAL_MEMORY") or 2048)
        ephemeral_disk = int(os.environ.get("MODAL_EPHEMERAL_DISK") or 10240)
        env = {
            "BENCHY_MANAGED": "true",
            "BENCHY_RUN": run_id or "none",
            "BENCHY_TRIAL": trial_id or "none",
            "BENCHY_PURPOSE": purpose,
        }
        try:
            remote = modal.Sandbox.create(
                app,
                image=image,
                cpu=cpu,
                memory=memory,
                ephemeral_disk=ephemeral_disk,
                timeout=max(60, int(recipe.timeout_seconds or 600)),
                allow_internet_access=bool(recipe.network),
                env=env,
                tags={"benchy.managed": "true", "benchy.run": run_id or "none",
                      "benchy.trial": trial_id or "none", "benchy.purpose": purpose},
            )
        except TypeError as exc:
            # SDK drift fallback: some versions reject tags/allow_internet_access.
            raise SandboxError(f"modal: sandbox create failed ({exc}); "
                               "the SDK API may have drifted") from exc
        except Exception as exc:  # noqa: BLE001
            raise SandboxError(f"modal: sandbox create failed: {type(exc).__name__}: {exc}") from exc
        sandbox = _RealModalSandbox(remote, recipe, sandbox_id, workdir, purpose, run_id, trial_id)
        try:
            sandbox._exec(f"mkdir -p {shlex.quote(workdir)}", timeout=60)
            for path, content in sorted(recipe.seed_files.items()):
                sandbox.put_text(path, content)
            for step in recipe.setup:
                result = sandbox.exec(step, timeout=recipe.timeout_seconds)
                if not result.ok:
                    raise SandboxError(
                        f"setup step failed ({result.exit_code}): {step}\n"
                        f"{result.combined_output()[:2000]}"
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

    def _image_for(self, modal: Any, recipe: Recipe) -> Any:
        """Map a python:* recipe to the closest Modal image.

        Modal has no `docker build` step; the image is a Debian base with
        Python installed. Setup steps are expected to install anything else.
        """
        image = modal.Image.debian_slim()
        image = image.apt_install("git", "bash", "coreutils", "findutils", "tar")
        # python:3.11-slim → python3 (debian slim ships python3 by default,
        # but install explicitly so `python` exists).
        image = image.pip_install("pytest")
        image = image.run_commands("which python3 && python3 --version", "ln -sf $(which python3) /usr/local/bin/python || true; ln -sf $(which python3) /usr/local/bin/python3 || true")  # noqa: E501
        return image

    @staticmethod
    def _try_git_baseline(sandbox: _RealModalSandbox, recipe: Recipe) -> str:
        check = sandbox.exec("command -v git", timeout=30)
        if not check.ok:
            return ""
        script = (
            f"git config --global --add safe.directory {shlex.quote(recipe.workdir)} >/dev/null 2>&1 || true; "
            f"git -C {shlex.quote(recipe.workdir)} rev-parse --git-dir >/dev/null 2>&1 || "
            f"git -C {shlex.quote(recipe.workdir)} init -q; "
            f"git -C {shlex.quote(recipe.workdir)} add -A; "
            f"git -C {shlex.quote(recipe.workdir)} -c user.email=evalops@local "
            f"-c user.name=evalops commit -q -m evalops-baseline --allow-empty && "
            f"git -C {shlex.quote(recipe.workdir)} rev-parse HEAD"
        )
        result = sandbox.exec(script, timeout=300)
        if not result.ok:
            raise SandboxError(f"baseline commit failed: {result.combined_output()[:1000]}")
        return result.stdout.strip().splitlines()[-1] if result.stdout.strip() else ""
