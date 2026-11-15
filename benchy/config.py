"""Runtime settings and local-first paths.

Everything the product owns lives under ``BENCHY_HOME`` (default ``~/.benchy``)
so a run can be moved, backed up, or verified without the API. Secrets are read
from the environment at the moment of use and are never persisted in contracts.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _bool_env(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _load_dotenv(path: Path) -> None:
    try:
        if not path.exists():
            return
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = value
    except OSError:
        return


@dataclass
class Settings:
    home: Path
    db_path: Path
    runs_dir: Path
    repos_dir: Path
    artifacts_dir: Path
    host: str = "127.0.0.1"
    port: int = 8787
    runtime: str = "auto"  # auto | docker | process | simulated
    sim_delay: float = 0.02
    worker_poll_s: float = 0.25
    lease_ttl_s: int = 60
    heartbeat_s: int = 15
    max_workers: int = 4
    auto_worker: bool = True
    public_url: str = ""
    demo_mode: bool = False
    # Hard per-trial ceiling. The task/manifest/run-budget resolution is
    # clamped to this; it exists to stop a malformed task.toml from starting
    # an effectively unbounded sandbox.
    max_trial_timeout_s: int = 8 * 60 * 60
    # Derived harness images are the default on Docker. Disable only for
    # debugging: the executor then uses the trial-time install (with the
    # exact-PyPI no-git fallback). Disclosed in the trial events.
    harness_image_prepare: bool = True
    harness_image_build_timeout_s: int = 1800
    # --- Phase 2 egress + sandbox hardening (additive; defaults preserve v1) ---
    egress_allow_hosts: tuple[str, ...] = ()
    egress_dns: tuple[str, ...] = ()
    egress_rate_per_min: int = 120
    sandbox_read_only_root: bool = False
    sandbox_user: str = ""
    sandbox_seccomp: str = ""
    sandbox_apparmor: str = ""
    sandbox_disk_mb: int = 2048
    sandbox_nofile: int = 1024
    sandbox_output_cap_bytes: int = 5_000_000
    # Disk safety: a run warns below the warn threshold and refuses to start
    # below the error threshold. Set either to 0 to disable that level.
    disk_warn_gb: float = 10.0
    disk_error_gb: float = 2.0
    extra: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(
        cls,
        home: str | os.PathLike[str] | None = None,
        *,
        ensure: bool = True,
    ) -> "Settings":
        root = Path(home or _env("BENCHY_HOME") or (Path.home() / ".benchy")).expanduser()
        # Local-first convenience: a project or home .env may name secret
        # environment variables. Values are never persisted or logged.
        for candidate in (Path.cwd() / ".env", root / ".env"):
            _load_dotenv(candidate)
        runs = Path(_env("BENCHY_RUNS_DIR") or (root / "runs"))
        repos = Path(_env("BENCHY_REPOS_DIR") or (root / "repos"))
        artifacts = Path(_env("BENCHY_ARTIFACTS_DIR") or (root / "artifacts"))
        settings = cls(
            home=root,
            db_path=Path(_env("BENCHY_DB") or (root / "benchy.db")),
            runs_dir=runs,
            repos_dir=repos,
            artifacts_dir=artifacts,
            host=_env("BENCHY_HOST", "127.0.0.1"),
            port=int(_env("BENCHY_PORT", "8787")),
            runtime=_env("BENCHY_RUNTIME", "auto").lower() or "auto",
            sim_delay=float(_env("BENCHY_SIM_DELAY", "0.02")),
            worker_poll_s=float(_env("BENCHY_WORKER_POLL_S", "0.25")),
            lease_ttl_s=int(_env("BENCHY_LEASE_TTL_S", "60")),
            heartbeat_s=int(_env("BENCHY_HEARTBEAT_S", "15")),
            max_workers=int(_env("BENCHY_MAX_WORKERS", "4")),
            auto_worker=_bool_env("BENCHY_AUTO_WORKER", True),
            public_url=_env("BENCHY_PUBLIC_URL"),
            demo_mode=_bool_env("BENCHY_DEMO", False),
            max_trial_timeout_s=int(_env("BENCHY_MAX_TRIAL_TIMEOUT_S", str(8 * 60 * 60))),
            harness_image_prepare=_bool_env("BENCHY_HARNESS_IMAGE_PREPARE", True),
            harness_image_build_timeout_s=int(
                _env("BENCHY_HARNESS_IMAGE_BUILD_TIMEOUT_S", "1800")
            ),
            egress_allow_hosts=tuple(
                item.strip()
                for item in _env("BENCHY_EGRESS_ALLOW", "").split(",")
                if item.strip()
            ),
            egress_dns=tuple(
                item.strip() for item in _env("BENCHY_EGRESS_DNS", "").split(",") if item.strip()
            ),
            egress_rate_per_min=int(_env("BENCHY_EGRESS_RATE_PER_MIN", "120")),
            sandbox_read_only_root=_bool_env("BENCHY_SANDBOX_READ_ONLY_ROOT", False),
            sandbox_user=_env("BENCHY_SANDBOX_USER", ""),
            sandbox_seccomp=_env("BENCHY_SANDBOX_SECCOMP", ""),
            sandbox_apparmor=_env("BENCHY_SANDBOX_APPARMOR", ""),
            sandbox_disk_mb=int(_env("BENCHY_SANDBOX_DISK_MB", "2048")),
            sandbox_nofile=int(_env("BENCHY_SANDBOX_NOFILE", "1024")),
            sandbox_output_cap_bytes=int(_env("BENCHY_SANDBOX_OUTPUT_CAP_BYTES", "5000000")),
            disk_warn_gb=float(_env("BENCHY_DISK_WARN_GB", "10")),
            disk_error_gb=float(_env("BENCHY_DISK_ERROR_GB", "2")),
        )
        if ensure:
            settings.ensure()
        return settings

    def ensure(self) -> None:
        for path in (self.home, self.runs_dir, self.repos_dir, self.artifacts_dir):
            path.mkdir(parents=True, exist_ok=True)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def db_url(self) -> str:
        return f"sqlite:///{self.db_path}"

    def run_dir(self, run_id: str) -> Path:
        path = self.runs_dir / run_id
        path.mkdir(parents=True, exist_ok=True)
        return path

    def run_events_path(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "events.jsonl"

    def run_bundle_dir(self, run_id: str) -> Path:
        return self.run_dir(run_id) / "bundle"

    def api_key_for(self, ref: str) -> str:
        """Resolve a ``secret://`` or ``env://NAME`` reference at use time.

        Only the reference is stored in contracts; the value never touches the
        database, an event, a report, or a bundle.
        """
        if not ref:
            return ""
        if ref.startswith("env://"):
            return os.environ.get(ref[len("env://") :], "")
        if ref.startswith("secret://"):
            name = ref.rsplit("/", 1)[-1]
            # Local mode: secrets are named environment variables. A keyring or
            # KMS adapter replaces this in cloud mode without changing contracts.
            return os.environ.get(name) or os.environ.get(name.upper(), "")
        if ref.startswith("secret-file://"):
            # Local setup-wizard keys live in a 0600 file under BENCHY_HOME.
            # Only the reference is persisted; the value is read at use time.
            relative = ref[len("secret-file://") :].lstrip("/")
            path = (self.home / relative).resolve()
            try:
                if self.home.resolve() not in path.parents:
                    return ""
                if not path.is_file():
                    return ""
                return path.read_text(encoding="utf-8").strip()
            except OSError:
                return ""
        return ""
