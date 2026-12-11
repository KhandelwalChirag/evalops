"""Execution adapters and group lifecycle.

``auto`` uses Docker when the daemon is reachable and otherwise a local process
sandbox. Both are labelled in the run metadata; local process mode is a
convenience runtime, not a security boundary. The verifier always gets a fresh
group, never the agent's.
"""

from __future__ import annotations

import shlex
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Any, Callable, Optional

from benchy.config import Settings
from benchy.domain import SandboxGroupRecord
from benchy.errors import BenchyError
from benchy.execution.base import (
    ExecResult,
    GroupStats,
    LocalGroup,
    SandboxError,
    apply_fsdiff,
    build_fsdiff,
    harness_tree_hash,
    harness_tree_snapshot,
    safe_relative,
    seed_file,
    snapshot_tree,
)
from benchy.hashing import hash_tree
from benchy.ids import new_id
from benchy.store import Store


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    try:
        proc = subprocess.run(
            ["docker", "version", "--format", "{{.Server.Version}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


class DockerGroup:
    """Adapter over the evalops Docker provider for a single group."""

    driver = "docker"

    def __init__(self, sandbox: Any, *, group_id: str, run_id: str, trial_id: str,
                 recipe_id: str, node_id: str, purpose: str):
        from evalops.exec.local_docker import DockerProvider

        self.sandbox = sandbox
        self.group_id = group_id
        self.run_id = run_id
        self.trial_id = trial_id
        self.recipe_id = recipe_id
        self.node_id = node_id
        self.purpose = purpose
        self.workspace = "/workspace"
        self.harness_dir = "/opt/benchy-harness"
        # §1.5: read-only overlay mount path, "" when the manifest has no overlay.
        self.overlay_dir = ""
        # Disclosed derived git layer for patch-mode groups ({} when unused).
        self.git_image: dict[str, Any] = {}
        self._destroyed = False
        self._logs: list[str] = []

    def seed(self, files: dict[str, str]) -> None:
        # DockerProvider already seeded through the recipe; this is for the
        # verifier's copied artifacts and late writes.
        for path, content in files.items():
            self.sandbox.put_text(path, content)

    def copy_harness(self, source: str | Path, subdir: str = ".") -> None:
        origin = Path(source) / subdir if subdir not in ("", ".") else Path(source)
        if not origin.exists():
            raise SandboxError(f"harness subdirectory not found: {origin}")
        with tempfile.TemporaryDirectory(prefix="benchy-harness-") as tmp:
            target = Path(tmp)
            for child in origin.iterdir():
                if child.name in {
                    ".git", "__pycache__", ".venv", "node_modules", ".env", ".aws", ".ssh",
                } or child.name.startswith("id_rsa") or child.suffix.lower() in {".pem", ".key"}:
                    continue
                if child.is_dir():
                    shutil.copytree(
                        child,
                        target / child.name,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".git"),
                    )
                else:
                    shutil.copy2(child, target / child.name)
            self.sandbox.copy_in(self.harness_dir, str(target))

    def install_overlay_runtime(self, source: str | Path) -> None:
        """Contribute ``overlay/runtime/**`` read-only at ``/opt/benchy-overlay``.

        §1.5: launch-only config (env, headless flags, shims) is contributed as
        files at a fixed path; the manifest's ``entrypoint.command_template``
        is never edited in place. The contributed tree is made read-only, so no
        overlay zone is writable at trial time.
        """
        from benchy.execution.harness_image import OVERLAY_DIR

        self.sandbox.copy_in(OVERLAY_DIR, str(source))
        self.sandbox.exec(f"chmod -R a-w {shlex.quote(OVERLAY_DIR)}", timeout=60)
        self.overlay_dir = OVERLAY_DIR

    def map_path(self, path: str) -> str:
        if path.startswith("/"):
            return path
        return f"/workspace/{safe_relative(path)}"

    def _with_env(self, cmd: str, env: Optional[dict[str, str]]) -> str:
        if not env:
            return cmd
        prefix = " ".join(f"{key}={shlex.quote(value)}" for key, value in env.items())
        return f"env {prefix} {cmd}"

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
        result = self.sandbox.exec(
            self._with_env(cmd, env),
            timeout=timeout or 900,
            cwd=str(cwd) if cwd is not None else None,
        )
        text = result.stdout + (("\n" + result.stderr) if result.stderr else "")
        self._logs.append(text)
        if on_line is not None:
            for line in text.splitlines():
                try:
                    on_line(line)
                except Exception:  # noqa: BLE001
                    pass
        return ExecResult(
            exit_code=result.exit_code,
            stdout=result.stdout,
            stderr=result.stderr,
            duration_s=result.duration_s,
            timed_out=result.timed_out,
        )

    def put_text(self, path: str, content: str) -> None:
        self.sandbox.put_text(path, content)

    def put_bytes(self, path: str, content: bytes) -> None:
        self.sandbox.put_bytes(path, content)

    def get_text(self, path: str) -> str:
        return self.sandbox.get_text(self.map_path(path))

    def exists(self, path: str) -> bool:
        return self.sandbox.exists(self.map_path(path))

    def tree_hash(self, path: str | None = None) -> str:
        return self.sandbox.tree_hash(path)

    def tree_file_hashes(self, path: str | None = None) -> dict[str, str]:
        return self.sandbox.tree_file_hashes(path)

    def snapshot(self) -> dict[str, str]:
        """Capture the workspace as text for full checkpoint fsdiff payloads.

        Docker groups have no host path; copy the declared workdir out and
        snapshot that tree. This is what makes real Docker checkpoints
        restorable instead of an empty ``kind=fsdiff`` payload.
        """
        from benchy.execution.base import snapshot_tree

        with tempfile.TemporaryDirectory(prefix="benchy-snapshot-") as tmp:
            copied = self.copy_out(self.workspace, tmp)
            if not copied:
                return {}
            relative = str(self.workspace).strip("/")
            root = Path(tmp) / relative if relative else Path(tmp)
            if not root.exists():
                # Defensive: some providers may preserve a different root.
                root = Path(tmp)
            return snapshot_tree(root)

    def diff(self) -> str:
        return self.sandbox.diff()

    def apply_patch(self, patch: str, *, root: Any = None) -> list[str]:
        self.sandbox.apply_patch(patch)
        return []

    def copy_out(self, path: str, host_dir: str | Path) -> list[str]:
        return self.sandbox.copy_out(self.map_path(path), str(host_dir))

    def stats(self) -> GroupStats:
        try:
            raw = self.sandbox.stats()
        except Exception:
            raw = {}
        return GroupStats(
            oom_killed=bool(raw.get("oom_killed", False)),
            exit_code=int(raw.get("exit_code", 0) or 0),
            extra={k: v for k, v in raw.items() if k not in {"oom_killed", "exit_code"}},
        )

    def logs(self, tail: int = 200) -> str:
        try:
            text = self.sandbox.logs(tail=tail)
        except Exception:
            text = ""
        return text or "".join(self._logs[-tail:])

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        try:
            self.sandbox.destroy()
        except Exception:
            pass


class GroupManager:
    def __init__(self, settings: Settings, store: Store, runtime: str | None = None):
        self.settings = settings
        self.store = store
        self.runtime = (runtime or settings.runtime or "auto").lower()
        self._docker_checked = False
        self._docker_ok = False
        self._docker_provider = None
        self._limiters: dict[str, Any] = {}
        self._harness_locks: dict[str, threading.Lock] = {}
        self._harness_locks_guard = threading.Lock()

    def _harness_lock(self, tag: str) -> threading.Lock:
        with self._harness_locks_guard:
            return self._harness_locks.setdefault(tag, threading.Lock())

    def _artifact_store(self) -> Any:
        """The content-addressed seam the build uses to re-materialise an overlay."""
        from benchy.artifacts import ArtifactStore

        return ArtifactStore(self.settings)

    @property
    def driver(self) -> str:
        if self.runtime == "docker":
            return "docker"
        if self.runtime == "simulated":
            return "process"
        if self.runtime in {"process", "local"}:
            return "process"
        # auto
        if not self._docker_checked:
            self._docker_checked = True
            self._docker_ok = docker_available()
        return "docker" if self._docker_ok else "process"

    @property
    def isolated(self) -> bool:
        return self.driver == "docker"

    def gateway_bind(self) -> tuple[str, str]:
        if self.driver != "docker":
            return "127.0.0.1", "127.0.0.1"
        # Resolve the host route deterministically instead of depending on an
        # intermittent name lookup. Docker Desktop exposes the host as the
        # special ``host.docker.internal`` DNS name (its bridge gateway is not
        # the host); native Linux containers reach the host on the egress
        # bridge's IPAM gateway. Both are resolved here, never guessed.
        advertise = ""
        try:
            info = subprocess.run(
                ["docker", "info", "--format", "{{.OperatingSystem}} {{.Name}}"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            desktop = info.returncode == 0 and "docker desktop" in (
                (info.stdout or "").lower()
            )
        except (OSError, subprocess.SubprocessError):
            desktop = False
        if desktop:
            return "0.0.0.0", "host.docker.internal"
        try:
            from evalops.exec.local_docker import (
                DOCKER_NETWORK_NAME,
                ensure_egress_network,
            )

            ensure_egress_network()
            proc = subprocess.run(
                [
                    "docker",
                    "network",
                    "inspect",
                    DOCKER_NETWORK_NAME,
                    "--format",
                    "{{(index .IPAM.Config 0).Gateway}}",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            candidate = (proc.stdout or "").strip()
            if proc.returncode == 0:
                parts = candidate.split(".")
                if len(parts) == 4 and all(part.isdigit() for part in parts):
                    advertise = candidate
        except (OSError, subprocess.SubprocessError):
            advertise = ""
        return "0.0.0.0", advertise or "host.docker.internal"

    def _docker(self):
        if self._docker_provider is None:
            from evalops.exec.local_docker import DockerProvider

            self._docker_provider = DockerProvider()
        return self._docker_provider

    def _policy_for(
        self,
        *,
        purpose: str,
        environment: dict[str, Any],
        task_metadata: dict[str, Any] | None = None,
        harness_manifest: dict[str, Any] | None = None,
        run_id: str = "",
        trial_id: str = "",
    ) -> Any:
        """Build + validate the egress policy for one group.

        Emits ``policy.denied`` and fails closed when a task/harness declares
        a blocked destination.  Verifier purposes never get a gateway route.
        """
        from benchy.network_policy import (
            RateLimiter,
            build_policy,
            denial_event,
            hardening_from_settings,
            is_verifier_purpose,
            validate_declared_hosts,
        )

        if is_verifier_purpose(purpose):
            gateway_host = None
        elif purpose in {"agent", "probe", "probe-repro", "health"}:
            _bind, advertise = self.gateway_bind()
            # Process driver advertises 127.0.0.1; docker advertises
            # host.docker.internal.  Probe groups run the harness smoke task,
            # so they need the same model route as an agent (and the
            # --add-host flag that makes host.docker.internal resolvable).
            gateway_host = advertise
        else:
            gateway_host = None
        policy = build_policy(
            purpose,
            task_environment=dict(environment or {}),
            task_metadata=dict(task_metadata or {}),
            harness_manifest=dict(harness_manifest or {}),
            gateway_host=gateway_host,
            settings=self.settings,
        )
        # The process driver shares the host network: enforcement is modeled
        # regardless of the network shape.  Docker keeps docker-bridge.
        if self.driver == "process" and not is_verifier_purpose(purpose):
            policy.enforcement = "modeled"
        problems = validate_declared_hosts(policy)
        if problems:
            for reason in problems:
                event = denial_event(
                    policy, policy.allowed_hosts[0] if policy.allowed_hosts else "", reason,
                    run_id=run_id, trial_id=trial_id,
                )
                try:
                    self.store.append_event(run_id or "run_onboarding", "policy.denied", event["data"], trial_id=trial_id or None)
                except Exception:
                    pass
            raise SandboxError(f"egress policy denied declared host(s): {'; '.join(problems)}")
        limiter = RateLimiter(policy.rate_per_min, policy.rate_burst)
        self._limiters.setdefault(trial_id or run_id, limiter)
        return policy, hardening_from_settings(self.settings)

    def check_egress(self, policy: Any, host: str, port: Optional[int] = None,
                     resolved_ip: Optional[str] = None, *, run_id: str = "",
                     trial_id: str = "") -> Any:
        """Evaluate one destination; emit ``policy.denied`` on denial."""
        from benchy.network_policy import denial_event

        limiter = self._limiters.get(trial_id or run_id)
        decision = policy.check(host, port, resolved_ip, limiter)
        if not decision.allowed:
            event = denial_event(
                policy, host, decision.reason, run_id=run_id, trial_id=trial_id,
                port=port, resolved_ip=resolved_ip or "",
            )
            try:
                self.store.append_event(run_id, "policy.denied", event["data"], trial_id=trial_id or None)
            except Exception:
                pass
        return decision

    def _overlay_runtime_dir(
        self, *, run_id: str, group_id: str, harness_manifest: dict[str, Any] | None
    ) -> Path | None:
        """Materialise the frozen overlay for a trial and return its runtime zone.

        §1.5: the bytes come from the content-addressed artifact, never a live
        workdir, and ``hash_tree`` must match the manifest digest. A mismatch is
        fatal (``SandboxError``) — the trial does not run against an overlay the
        manifest does not describe. ``None`` means the manifest has no overlay,
        or the overlay contributes no launch config.
        """
        overlay = dict(
            ((harness_manifest or {}).get("metadata") or {}).get("overlay") or {}
        )
        digest = str(overlay.get("digest") or "").strip()
        if not digest:
            return None
        from benchy.artifacts import ArtifactStore
        from benchy.onboarding.overlay import OverlayIntegrityError, materialise_overlay

        target = self.settings.run_dir(run_id) / "overlays" / group_id
        try:
            root = materialise_overlay(
                ArtifactStore(self.settings),
                str(overlay.get("artifact_sha256") or ""),
                digest,
                target,
            )
        except OverlayIntegrityError as exc:
            raise SandboxError(
                f"overlay for run {run_id} does not match its manifest digest: {exc}"
            ) from exc
        runtime = root / "runtime"
        return runtime if runtime.is_dir() else None

    def _prepare_harness_image(
        self,
        *,
        base_image: str,
        harness_manifest: dict[str, Any],
        harness_content_hash: str,
        harness_source_path: str | Path | None,
        harness_source_subdir: str,
    ) -> Any:
        """Build/reuse the derived harness image for an agent group.

        Raises :class:`HarnessImageError` (a ``SandboxError``) on an
        unavailable base image or failed build; the executor maps that to
        ``INFRA_ENV`` with the actionable message intact.
        """
        from benchy.execution.harness_image import (
            build_docker_harness_image,
            docker_image_exists,
            docker_image_id,
            docker_image_user,
            prepare_harness_image,
        )

        prepared = prepare_harness_image(
            base_image=base_image,
            manifest=harness_manifest,
            content_hash=harness_content_hash,
            source_path=harness_source_path,
            source_subdir=harness_source_subdir,
            image_id=docker_image_id,
            image_user=docker_image_user,
            image_exists=docker_image_exists,
            build=lambda plan, context: build_docker_harness_image(
                plan,
                context,
                timeout_s=int(self.settings.harness_image_build_timeout_s or 1800),
            ),
            lock_for=self._harness_lock,
            overlay_store=self._artifact_store(),
        )
        return prepared

    def _prepare_git_image(self, *, base_image: str) -> Any:
        """Derive a git-capable image for a patch-mode group.

        Patch collection (``git diff``) and patch application (``git apply``)
        both run inside the sandbox, so an image without git would exclude a
        trial after the model already answered. Raises
        :class:`HarnessImageError` (``INFRA_ENV``) rather than running the
        trial without a way to collect evidence.
        """
        from benchy.execution.harness_image import (
            build_docker_derived_image,
            docker_image_exists,
            docker_image_id,
            docker_image_user,
            prepare_git_image,
        )

        return prepare_git_image(
            base_image=base_image,
            image_id=docker_image_id,
            image_user=docker_image_user,
            image_exists=docker_image_exists,
            build=lambda tag, dockerfile: build_docker_derived_image(
                tag,
                dockerfile,
                timeout_s=int(self.settings.harness_image_build_timeout_s or 1800),
            ),
            lock_for=self._harness_lock,
        )

    def create(
        self,
        *,
        run_id: str,
        trial_id: str,
        purpose: str,
        recipe_id: str,
        environment: dict[str, Any],
        resources: dict[str, Any],
        seed_files: dict[str, str] | None = None,
        node_id: str = "node_local",
        task_metadata: dict[str, Any] | None = None,
        harness_manifest: dict[str, Any] | None = None,
        harness_content_hash: str = "",
        harness_source_path: str | Path | None = None,
        harness_source_subdir: str = ".",
        requires_patch: bool = False,
    ) -> Any:
        group_id = new_id("grp")
        network_policy, hardening = self._policy_for(
            purpose=purpose, environment=dict(environment or {}),
            task_metadata=task_metadata, harness_manifest=harness_manifest,
            run_id=run_id, trial_id=trial_id,
        )
        record = SandboxGroupRecord(
            group_id=group_id,
            run_id=run_id,
            trial_id=trial_id,
            recipe_id=recipe_id,
            node_id=node_id,
            purpose=purpose,
            state="REQUESTED",
            driver=self.driver,
        )
        self.store.save_group(record)
        harness_image: dict[str, Any] = {}
        git_image: dict[str, Any] = {}
        if self.driver == "docker":
            from benchy.execution.harness_image import HarnessImageError
            from evalops.core.recipe import Recipe

            base_image = str(environment.get("base_image") or "python:3.12-slim")
            workdir = str(environment.get("workdir") or "/workspace")
            # §1.5: contribute overlay/runtime/** read-only. Materialised (and
            # digest-verified) before any container exists, so a tampered overlay
            # fails as a clean infra error instead of leaking a sandbox.
            try:
                overlay_runtime = self._overlay_runtime_dir(
                    run_id=run_id, group_id=group_id, harness_manifest=harness_manifest
                )
            except SandboxError:
                record.state = "FAILED"
                self.store.save_group(record)
                raise
            # Agent/probe groups run the harness: derive one image per
            # (base image id, harness content) with the harness preinstalled.
            # Verifier groups never need it. A build failure is loud (INFRA_ENV
            # in the executor); the trial never silently runs harness-less.
            if (
                harness_manifest
                and purpose in {"agent", "probe", "probe-repro", "health"}
                and self.settings.harness_image_prepare
            ):
                try:
                    prepared = self._prepare_harness_image(
                        base_image=base_image,
                        harness_manifest=dict(harness_manifest),
                        harness_content_hash=harness_content_hash,
                        harness_source_path=harness_source_path,
                        harness_source_subdir=harness_source_subdir,
                    )
                except Exception as exc:  # noqa: BLE001 - always an infra failure
                    record.state = "FAILED"
                    self.store.save_group(record)
                    if isinstance(exc, HarnessImageError):
                        raise
                    raise HarnessImageError(
                        f"could not prepare the harness image from {base_image!r}: {exc}",
                        base_image=base_image,
                        detail=str(exc),
                    ) from exc
                harness_image = prepared.to_dict()
                if prepared.preinstalled:
                    base_image = prepared.tag
            # Patch mode collects `git diff` inside the sandbox and re-applies
            # it with `git apply` in a fresh verifier sandbox. Both need git in
            # the image; derive it once per (base image content) instead of
            # excluding a finished trial as INFRA_SANDBOX at collection time.
            # A failed derivation is an infra failure like a failed harness
            # build, and the stored group is marked FAILED so it cannot be
            # mistaken for one that is still being provisioned.
            if requires_patch:
                try:
                    prepared_git = self._prepare_git_image(base_image=base_image)
                except Exception as exc:  # noqa: BLE001 - always an infra failure
                    record.state = "FAILED"
                    self.store.save_group(record)
                    if isinstance(exc, HarnessImageError):
                        raise
                    raise HarnessImageError(
                        f"could not prepare the git-capable image from "
                        f"{base_image!r} for patch collection: {exc}",
                        base_image=base_image,
                        detail=str(exc),
                    ) from exc
                base_image = prepared_git.tag
                git_image = prepared_git.to_dict()
            recipe = Recipe(
                recipe_id=recipe_id,
                base_image=base_image,
                workdir=workdir,
                # Only the agent/probe needs the model gateway. A verifier is
                # deliberately network-less unless a task explicitly says
                # otherwise.
                network=purpose in {"agent", "probe", "probe-repro", "health"},
                timeout_seconds=int(resources.get("timeout_s") or 900),
                seed_files=dict(seed_files or environment.get("files") or {}),
                resources={
                    "cpus": float(resources.get("cpus") or 1.0),
                    "memory_mb": int(resources.get("memory_mb") or 1024),
                },
                manage_git=True,
            )
            try:
                provider = self._docker()
                sandbox = provider.create(
                    recipe,
                    purpose=f"{trial_id}-{purpose}",
                    run_id=run_id,
                    trial_id=trial_id,
                    network_policy=network_policy,
                    sandbox_hardening=hardening,
                )
            except Exception as exc:
                record.state = "FAILED"
                self.store.save_group(record)
                raise SandboxError(f"docker group creation failed: {exc}") from exc
            group = DockerGroup(
                sandbox,
                group_id=group_id,
                run_id=run_id,
                trial_id=trial_id,
                recipe_id=recipe_id,
                node_id=node_id,
                purpose=purpose,
            )
            # The task's declared workdir is authoritative for real benchmarks
            # (Terminal-Bench uses /app, not the demo harness /workspace).
            group.workspace = workdir
            # The executor reads these attributes to skip the trial-time
            # install and disclose the derived image in events/reports.
            group.harness_image = harness_image.get("tag", "")
            group.harness_image_base = harness_image.get("base_image", "")
            group.harness_image_cache_hit = bool(harness_image.get("cache_hit"))
            group.harness_preinstalled = bool(harness_image.get("preinstalled"))
            group.harness_install = dict(harness_image.get("install") or {})
            group.git_image = dict(git_image)
            if overlay_runtime is not None:
                group.install_overlay_runtime(overlay_runtime)
        else:
            root = self.settings.run_dir(run_id) / "sandboxes" / group_id
            group = LocalGroup(
                group_id=group_id,
                run_id=run_id,
                trial_id=trial_id,
                recipe_id=recipe_id,
                node_id=node_id,
                purpose=purpose,
                root=root,
                memory_mb=int(resources.get("memory_mb") or 1024),
                cpus=float(resources.get("cpus") or 1.0),
                timeout_s=int(resources.get("timeout_s") or 900),
            )
            group.harness_image = ""
            group.harness_image_base = ""
            group.harness_image_cache_hit = False
            group.harness_preinstalled = False
            group.harness_install = {}
            if seed_files:
                group.seed(seed_files)
        record.state = "READY"
        try:
            from benchy.network_policy import describe_runtime

            record.stats = {
                "driver": self.driver,
                "isolated": self.isolated,
                **describe_runtime(self.driver, network_policy),
                "network_policy": network_policy.to_dict(),
                "sandbox_hardening": hardening.to_dict(),
            }
            if harness_image:
                record.stats["harness_image"] = dict(harness_image)
            if git_image:
                record.stats["git_image"] = dict(git_image)
        except Exception:
            record.stats = {"driver": self.driver, "isolated": self.isolated}
        self.store.save_group(record)
        # Attach the effective policy so the executor/investigators can audit
        # it without recomputing.  Local groups also carry the disclosure.
        try:
            group.network_policy = network_policy  # type: ignore[attr-defined]
            group.sandbox_hardening = hardening  # type: ignore[attr-defined]
        except Exception:
            pass
        return group

    def destroy(self, group: Any) -> None:
        try:
            group.destroy()
        finally:
            try:
                records = self.store.list_groups(group.run_id)
                for record in records:
                    if record.group_id == group.group_id:
                        record.state = "DESTROYED"
                        record.destroyed_at = __import__("time").time()
                        record.stats = {**record.stats, **group.stats().to_dict()}
                        self.store.save_group(record)
            except Exception:
                pass

    def gc(self) -> dict[str, Any]:
        """Reconcile sandbox groups against live leases (startup/periodic).

        A group whose trial has no active lease is dead. Local directories are
        removed; Docker containers are removed by the provider reconcile path
        when available. The operation is idempotent and label/run scoped.
        """
        removed: list[str] = []
        updated: list[str] = []
        for record in self.store.list_all_groups():
            if record.state == "DESTROYED":
                continue
            lease = self.store.active_lease(record.trial_id)
            if lease is not None:
                continue
            if self.driver != "docker":
                root = self.settings.run_dir(record.run_id) / "sandboxes" / record.group_id
                if root.exists():
                    import shutil

                    shutil.rmtree(root, ignore_errors=True)
            record.state = "DESTROYED"
            record.destroyed_at = __import__("time").time()
            self.store.save_group(record)
            removed.append(record.group_id)
            updated.append(record.run_id)
        if removed:
            for run_id in set(updated):
                self.store.append_event(
                    run_id,
                    "sandbox.gc",
                    {"removed": len([g for g in removed]), "group_ids": removed[:50]},
                )
        if self.driver == "docker":
            # Reconcile labelled containers for runs that have no live group.
            runs = {
                record.run_id
                for record in self.store.list_all_groups()
                if record.state == "DESTROYED"
            }
            for run_id in runs:
                active = [
                    record
                    for record in self.store.list_groups(run_id)
                    if record.state != "DESTROYED"
                    and self.store.active_lease(record.trial_id) is not None
                ]
                if not active:
                    try:
                        self._docker().reconcile(run_id)
                    except Exception:
                        pass
        return {"removed": len(removed), "group_ids": removed}
