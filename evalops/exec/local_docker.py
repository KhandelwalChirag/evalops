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
import posixpath
import shlex
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from evalops.core.recipe import Recipe
from evalops.exec.base import ExecResult, ExecutionProvider, Sandbox, SandboxError


def _tree_scan_command(target: str) -> str:
    """``find``/``sha256sum`` over a tree, pruning ``hash_tree``'s exclusions.

    The set is ``evalops.core.hashing.DEFAULT_EXCLUDES`` plus ``*.pyc`` (this
    driver's historical exclusion), so ``__pycache__``/``.venv``/``node_modules``
    cannot make a clean trial look like a mutated harness tree.
    """
    from evalops.core.hashing import DEFAULT_EXCLUDES

    prune = " -o ".join(
        f"-name {shlex.quote(name)}" for name in sorted(DEFAULT_EXCLUDES)
    )
    return (
        f"find {shlex.quote(target)} \\( {prune} -o -name '*.pyc' \\) -prune "
        f"-o -type f -print0 | sort -z | xargs -0 -r sha256sum"
    )

# One build lock per image tag. `docker build` is expensive and the previous
# check-then-build sequence let N workers build the same tag concurrently.
_BUILD_LOCKS: dict[str, threading.Lock] = {}
_BUILD_LOCKS_GUARD = threading.Lock()


def _build_lock(tag: str) -> threading.Lock:
    with _BUILD_LOCKS_GUARD:
        return _BUILD_LOCKS.setdefault(tag, threading.Lock())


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


# --- Phase 2 egress + sandbox hardening ------------------------------------
# The policy objects are duck-typed (benchy.network_policy.NetworkPolicy /
# SandboxHardening or plain dicts) so this module never imports benchy
# (benchy.factory imports this module; the reverse would be circular).

DOCKER_NETWORK_NAME = "benchy-egress"
ALLOWED_CAP_ADD = ("DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID")
DEFAULT_DNS_SERVERS = ("1.1.1.1", "8.8.8.8")


def _attr(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _policy_network_mode(policy: Any, purpose: str) -> str:
    """Return ``none`` or the custom bridge name for a duck-typed policy."""
    if "verifier" in (purpose or "").lower():
        return "none"
    if policy is None:
        return ""  # caller falls back to recipe.network (v1)
    method = getattr(policy, "network_mode", None)
    if callable(method):
        try:
            value = str(method() or "").strip()
        except Exception:
            value = ""
        if value:
            return value
    value = str(_attr(policy, "network", "") or "").strip()
    if value in {"none", DOCKER_NETWORK_NAME}:
        return value
    gateway = _attr(policy, "gateway_host", None)
    allowed = _attr(policy, "allowed_hosts", []) or []
    if gateway is None and not allowed:
        return "none"
    return DOCKER_NETWORK_NAME


def _policy_dns_servers(policy: Any) -> list[str]:
    servers = _attr(policy, "dns_servers", None)
    if servers:
        return [str(s).strip() for s in servers if str(s).strip()]
    return list(DEFAULT_DNS_SERVERS)


def _policy_gateway(policy: Any) -> Optional[str]:
    gateway = _attr(policy, "gateway_host", None)
    return str(gateway) if gateway else None


def _policy_enforcement(policy: Any) -> str:
    return str(_attr(policy, "enforcement", "modeled") or "modeled")


def ensure_egress_network() -> bool:
    """Ensure the dedicated bridge exists.  Returns True when ready.

    On failure the caller falls back to the default bridge; the policy
    checker + metadata pinning still apply and the fallback is disclosed in
    container labels.  Host iptables/NAT is the documented seam for kernel
    enforcement (see benchy.network_policy.HostNatAdapter).
    """
    inspect = _run(["docker", "network", "inspect", DOCKER_NETWORK_NAME], timeout=30)
    if inspect.returncode == 0:
        return True
    create = _run(
        ["docker", "network", "create", "--driver", "bridge",
         "--label", "benchy.managed=true", "--label", "benchy.network=egress",
         DOCKER_NETWORK_NAME],
        timeout=60,
    )
    return create.returncode == 0


def _hardening_flags(hardening: Any, recipe: Recipe) -> list[str]:
    flags: list[str] = []
    if hardening is None:
        return flags
    # Disk limit is modeled (labels + host-side accounting), never
    # --storage-opt size=... which requires overlay-over-xfs/pquota and
    # aborts `docker run` on common local setups.
    nofile = _attr(hardening, "nofile", None)
    if nofile:
        flags += ["--ulimit", f"nofile={int(nofile)}:{int(nofile)}"]
    output_cap = int(_attr(hardening, "output_cap_bytes", 5_000_000) or 5_000_000)
    flags += ["--log-opt", f"max-size={max(1, output_cap // 1_000_000)}m", "--log-opt", "max-file=3"]
    run_as = str(_attr(hardening, "run_as_user", "") or "")
    if run_as:
        flags += ["--user", run_as]
    seccomp = str(_attr(hardening, "seccomp_profile", "") or "")
    if seccomp:
        flags += ["--security-opt", f"seccomp={seccomp}"]
    apparmor = str(_attr(hardening, "apparmor_profile", "") or "")
    if apparmor:
        flags += ["--security-opt", f"apparmor={apparmor}"]
    if bool(_attr(hardening, "read_only_root", False)):
        flags += ["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=100m"]
        workdir = (getattr(recipe, "workdir", "") or "").strip()
        if workdir and workdir not in {"/", "/tmp"}:
            flags += ["--tmpfs", f"{workdir}:rw,noexec,nosuid,size=500m"]
    return flags


def docker_run_flags(
    recipe: Recipe,
    purpose: str,
    *,
    run_id: str = "",
    trial_id: str = "",
    sandbox_id: str = "benchy-agent",
    network_policy: Any = None,
    sandbox_hardening: Any = None,
    bridge_ready: bool = False,
) -> list[str]:
    """Build the complete ``docker run`` argv (dry-run testable, no daemon).

    Preserves v1 when ``network_policy`` is None: verifier and
    ``network=False`` recipes get ``--network none``; networked recipes reach
    the host gateway.  When a policy is supplied it governs: ``none`` for
    verifiers and for agents with neither a gateway route nor declared hosts,
    otherwise the dedicated ``benchy-egress`` bridge with controlled DNS.
    """
    run_cmd = ["docker", "run", "-d", "--name", sandbox_id]
    _pids = int(_attr(sandbox_hardening, "pids_limit", 512) or 512) if sandbox_hardening is not None else 512
    run_cmd += [
        "--cap-drop", "ALL",
        "--cap-add", "DAC_OVERRIDE",
        "--cap-add", "CHOWN",
        "--cap-add", "FOWNER",
        "--cap-add", "SETUID",
        "--cap-add", "SETGID",
        "--security-opt", "no-new-privileges",
        "--pids-limit", str(_pids),
        "--label", "benchy.managed=true",
        "--label", f"benchy.run={run_id or 'none'}",
        "--label", f"benchy.trial={trial_id or 'none'}",
        "--label", f"benchy.purpose={purpose}",
        "--add-host", "metadata.google.internal:127.0.0.1",
        "--add-host", "metadata:127.0.0.1",
    ]
    # Additive sandbox hardening (ulimits/disk/output/user/seccomp/apparmor/
    # read-only).  Defaults preserve v1: read_only off, user empty (image
    # USER is respected), seccomp/apparmor unset.  Pids is resolved above.
    run_cmd += _hardening_flags(sandbox_hardening, recipe)
    resources = getattr(recipe, "resources", None) or {}
    if resources.get("cpus"):
        run_cmd += ["--cpus", str(resources["cpus"])]
    if resources.get("memory_mb"):
        run_cmd += ["--memory", f"{int(resources['memory_mb'])}m"]
    if network_policy is None:
        if not getattr(recipe, "network", False) or "verifier" in (purpose or "").lower():
            run_cmd += ["--network", "none"]
        else:
            run_cmd += ["--add-host", "host.docker.internal:host-gateway"]
    else:
        mode = _policy_network_mode(network_policy, purpose)
        run_cmd += ["--label", f"benchy.network={mode or 'default'}"]
        run_cmd += ["--label", f"benchy.network.enforcement={_policy_enforcement(network_policy)}"]
        if mode == "none":
            run_cmd += ["--network", "none"]
        elif mode == DOCKER_NETWORK_NAME:
            if bridge_ready:
                run_cmd += ["--network", DOCKER_NETWORK_NAME]
            # else: fall back to the default bridge (same flags below) and
            # disclose via label; metadata pinning + DNS still apply.
            if not bridge_ready:
                run_cmd += ["--label", "benchy.network.bridge_fallback=true"]
            for dns in _policy_dns_servers(network_policy):
                run_cmd += ["--dns", dns]
            if _policy_gateway(network_policy):
                run_cmd += ["--add-host", "host.docker.internal:host-gateway"]
        else:
            # Unknown policy shape: keep the v1 gateway route so a caller
            # mistake cannot strand the demo without a gateway.
            run_cmd += ["--add-host", "host.docker.internal:host-gateway"]
    run_cmd += ["sleep", "infinity"]
    return run_cmd


class DockerSandbox(Sandbox):
    def __init__(
        self,
        container_id: str,
        recipe: Recipe,
        sandbox_id: str,
        has_git: bool = True,
        baseline_commit: str = "",
        purpose: str = "agent",
        run_id: str = "",
        trial_id: str = "",
    ):
        self.container_id = container_id
        self.recipe = recipe
        self.sandbox_id = sandbox_id
        self.has_git = has_git
        self.purpose = purpose
        self.run_id = run_id
        self.trial_id = trial_id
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
        workdir = shlex.quote(cwd or self.recipe.workdir)
        full = f"cd {workdir} && {cmd}"
        try:
            proc = subprocess.run(
                ["docker", "exec", self.container_id, "bash", "-lc", full],
                capture_output=True, text=True, timeout=timeout, check=False,
            )
        except subprocess.TimeoutExpired:
            # The exec *client* is killed by the Python timeout; the process
            # inside the container would otherwise linger forever (`sleep
            # infinity` plus an orphan harness). Kill the sandbox: the trial is
            # an infrastructure timeout and the retry gets a fresh one.
            _run(["docker", "kill", self.container_id], timeout=30)
            return ExecResult(124, "", f"timeout after {timeout}s", time.time() - started, timed_out=True)
        return ExecResult(proc.returncode, proc.stdout, proc.stderr, time.time() - started)

    def stats(self) -> dict:
        """Sample container resource state for the deterministic watchdog."""
        self._assert_alive()
        stats: dict = {}
        proc = _run(
            ["docker", "stats", "--no-stream", "--format", "{{json .}}", self.container_id],
            timeout=30,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            try:
                raw = json.loads(proc.stdout.strip().splitlines()[-1])
                stats["cpu_pct"] = _percent(raw.get("CPUPerc"))
                mem_used, mem_limit = _memory(raw.get("MemUsage"))
                stats["mem_bytes"] = mem_used
                stats["mem_limit_bytes"] = mem_limit
                stats["pids"] = _int_or_zero(str(raw.get("PIDs", "0")).split("/")[0])
                net = str(raw.get("NetIO", "")).split("/")
                if len(net) == 2:
                    stats["net_rx_bytes"] = _bytes(net[0])
                    stats["net_tx_bytes"] = _bytes(net[1])
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        inspect = _run(
            ["docker", "inspect", "--format", "{{json .State}}", self.container_id],
            timeout=30,
        )
        if inspect.returncode == 0 and inspect.stdout.strip():
            try:
                state = json.loads(inspect.stdout)
                stats["oom_killed"] = bool(state.get("OOMKilled"))
                stats["status"] = state.get("Status", "")
                stats["exit_code"] = state.get("ExitCode", 0)
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        return stats

    def logs(self, tail: int = 200) -> str:
        self._assert_alive()
        proc = _run(["docker", "logs", "--tail", str(max(1, tail)), self.container_id], timeout=30)
        return (proc.stdout or "") + (proc.stderr or "")

    def _ensure_parent(self, parent: str) -> None:
        """Create a parent dir, falling back to root for non-root images.

        Task images may declare ``USER nobody`` (risk-scorer-replay does), while
        gold and verifier inputs are staged by the harness at absolute paths
        such as ``/solution``. The default exec user then cannot create the
        directory even though the harness owns container provisioning. Retry
        as root before calling it an infrastructure failure; only the parent
        directory is created by root, and files remain world-readable.
        """
        mkdir = _run(
            ["docker", "exec", self.container_id, "mkdir", "-p", parent], timeout=60
        )
        if mkdir.returncode == 0:
            return
        root = _run(
            ["docker", "exec", "-u", "0", self.container_id, "mkdir", "-p", parent],
            timeout=60,
        )
        if root.returncode != 0:
            raise SandboxError(f"mkdir for {parent} failed: {mkdir.stderr.strip()}")

    def put_text(self, path: str, content: str) -> None:
        self.put_bytes(path, content.encode("utf-8"))

    def put_bytes(self, path: str, content: bytes) -> None:
        self._assert_alive()
        remote = path if path.startswith("/") else f"{self.recipe.workdir}/{path}"
        parent = os.path.dirname(remote) or "/"
        self._ensure_parent(parent)
        with tempfile.NamedTemporaryFile("wb", suffix=".put", delete=False) as tmp:
            tmp.write(content)
            tmp_path = tmp.name
        try:
            proc = _run(["docker", "cp", tmp_path, f"{self.container_id}:{remote}"])
            if proc.returncode != 0:
                raise SandboxError(f"docker cp failed: {proc.stderr.strip()}")
            # `docker cp` preserves the host temp file's 0600 mode. Verifier
            # workers and harness processes may run as a different uid, so
            # make copied files world-readable; otherwise a verifier can fail
            # with PermissionError even though the artifact is present.
            chmod = _run(
                ["docker", "exec", self.container_id, "bash", "-lc",
                 f"chmod 0644 {shlex.quote(remote)}"],
                timeout=60,
            )
            if chmod.returncode != 0:
                # A root-owned file written by docker cp cannot be chmodded by
                # a non-root image user; root owns the staging action too.
                chmod = _run(
                    ["docker", "exec", "-u", "0", self.container_id, "bash", "-lc",
                     f"chmod 0644 {shlex.quote(remote)}"],
                    timeout=60,
                )
            if chmod.returncode != 0:
                raise SandboxError(f"chmod failed for {remote}: {chmod.stderr.strip()}")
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
        cmd = f"cd {self.recipe.workdir} && {_tree_scan_command(target)}"
        proc = _run(["docker", "exec", self.container_id, "bash", "-lc", cmd], timeout=120)
        if proc.returncode != 0:
            raise SandboxError(f"tree_hash failed: {proc.stderr.strip()}")
        from evalops.core.hashing import sha256_text

        return sha256_text(proc.stdout)

    def tree_file_hashes(self, path: Optional[str] = None) -> dict[str, str]:
        """``relative path -> sha256`` for a tree, same predicate as ``tree_hash``.

        Used by the trial-time harness-tree assertion to name the paths that
        moved, without a second exclusion rule that could drift from the digest.
        """
        self._assert_alive()
        target = path or "."
        cmd = f"cd {self.recipe.workdir} && {_tree_scan_command(target)}"
        proc = _run(["docker", "exec", self.container_id, "bash", "-lc", cmd], timeout=120)
        if proc.returncode != 0:
            raise SandboxError(f"tree_file_hashes failed: {proc.stderr.strip()}")
        files: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            digest, _, name = line.partition("  ")
            if not name:
                continue
            relative = posixpath.relpath(name, target) if target not in {"", "."} else posixpath.normpath(name)
            files[relative] = digest
        return files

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

    def security_profile(self) -> dict[str, Any]:
        """Declared isolation profile (mirrors ``docker_run_flags``).

        The container boundary is real: fresh container per trial, no host
        mounts or Docker socket, dropped capabilities with only the narrow
        staged-file/installer set added, ``no-new-privileges``, and
        pids/memory/CPU limits. Verifier containers are ``--network none``.
        Agent egress uses the dedicated bridge with controlled DNS and
        metadata pinning, but destination filtering is modeled by the policy
        checker — host iptables/NAT rules are not installed.
        """
        return {
            "provider": "docker",
            "isolation": (
                "fresh container per trial; no host mounts or Docker socket; "
                "--cap-drop ALL with narrow cap-add; no-new-privileges; "
                "pids/memory/CPU limits"
            ),
            "hard_boundary": True,
            "host_mounts": False,
            "docker_socket": False,
            "non_root": False,  # image USER is respected; not forced non-root
            "network": (
                "verifier containers --network none; agent uses the "
                "benchy-egress bridge with controlled DNS and metadata "
                "pinning; agent destination filtering is modeled by the "
                "policy checker, not host iptables/NAT"
            ),
            "metadata_pinning": True,
            "cap_drop": ["ALL"],
            "cap_add": list(ALLOWED_CAP_ADD),
            "no_new_privileges": True,
        }

    def startup_check(self) -> Optional[str]:
        try:
            proc = _run(["docker", "version", "--format", "{{.Server.Version}}"], timeout=30)
        except SandboxError as exc:
            return str(exc)
        if proc.returncode != 0:
            return f"docker daemon unreachable: {proc.stderr.strip()}"
        return None

    def reconcile(self, run_id: str) -> int:
        """Remove containers left behind for a run after a controller crash."""
        proc = _run(
            [
                "docker", "ps", "-aq",
                "--filter", "label=benchy.managed=true",
                "--filter", f"label=benchy.run={run_id}",
            ],
            timeout=60,
        )
        if proc.returncode != 0:
            return 0
        ids = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        removed = 0
        for container_id in ids:
            result = _run(["docker", "rm", "-f", container_id], timeout=120)
            if result.returncode == 0:
                removed += 1
        return removed

    def create(self, recipe: Recipe, purpose: str, *, run_id: str = "", trial_id: str = "",
               network_policy: Any = None, sandbox_hardening: Any = None) -> DockerSandbox:
        """Create a sandbox.  ``network_policy`` governs egress when given.

        Without a policy the v1 ``recipe.network`` behaviour is preserved
        (network-less when ``network`` is false, host-gateway route when
        true), so direct provider callers and the Docker integration suite
        are unaffected.  With a policy, egress follows the deny-by-default
        allowlist: verifiers and agents without a gateway/declared host get
        ``--network none``; others get the dedicated egress bridge.
        """
        sandbox_id = f"benchy-{purpose}-{uuid.uuid4().hex[:10]}"
        image = self._ensure_image(recipe)
        bridge_ready = False
        if network_policy is not None and _policy_network_mode(network_policy, purpose) == DOCKER_NETWORK_NAME:
            try:
                bridge_ready = ensure_egress_network()
            except Exception:
                bridge_ready = False
        run_cmd = docker_run_flags(
            recipe, purpose, run_id=run_id, trial_id=trial_id,
            sandbox_id=sandbox_id, network_policy=network_policy,
            sandbox_hardening=sandbox_hardening, bridge_ready=bridge_ready,
        )
        # docker_run_flags ends with the container command; insert the image
        # before it: ["docker","run","-d","--name",id, ...flags, "sleep","infinity"].
        run_cmd[-2:-2] = [image]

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
