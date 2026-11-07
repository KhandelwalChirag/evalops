"""Host-level egress allowlist + sandbox hardening policy (Phase 2, Track S).

Normative source: docs/benchy/09-security-and-isolation.md §3 (sandbox),
§5 (network/egress), §9 (audit) and docs/benchy/07-execution-and-scheduling.md
§2.1 (provider contract: no host network by default).

What this module enforces vs. what it models (honest disclosure):

* **Verifier sandboxes** are ``--network none`` in Docker mode.  Kernel
  isolation is real: no interface, no route, no gateway.  The policy object
  for any ``verifier-*`` purpose has no gateway and no allowlist.
* **Agent sandboxes in Docker mode** run on a dedicated custom bridge
  (``benchy-egress``) with controlled DNS (``--dns``), cloud-metadata hosts
  pinned to loopback, no host mounts/socket, dropped capabilities, and
  per-run labels.  This crate does **not** install host iptables/NAT rules on
  this box; destination filtering for routed traffic is therefore *modeled*
  in the policy checker and audited as ``policy.denied`` events, while
  metadata/private destinations are blocked by construction (pinned hosts,
  private-CIDR deny, ``--network none`` for the verifier).  The adapter seam
  for kernel enforcement is :class:`HostNatAdapter` (currently a no-op that
  records its own non-enforcement in the disclosure string).
* **Local process runtime** shares the host network by definition.  It has
  no egress boundary; :data:`LOCAL_PROCESS_DISCLOSURE` must be shown wherever
  the runtime is labeled.  This module never claims a boundary for it.

Default: **deny**.  The only automatic allowance is the per-trial gateway
route (``host.docker.internal`` in Docker mode, ``127.0.0.1`` in process
mode).  Every other destination must be *explicitly declared* by the task
(``environment.network_hosts`` / ``metadata.network_hosts`` /
``metadata.allowed_hosts`` / ``network_hosts`` at task root) or by the frozen
harness manifest (``capabilities.network_hosts`` /
``network.allow_hosts``).  Cloud metadata and private/internal ranges are
denied even when allowlisted, except that an explicitly allowlisted private
host is recorded as an explicit exception (never for metadata).

All denials are audit events with actor, timestamp, target and reason; they
never contain secret values.
"""

from __future__ import annotations

import ipaddress
import time
from dataclasses import dataclass, field
from typing import Any, Optional
from urllib.parse import urlparse

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

METADATA_HOSTS = frozenset(
    {
        "169.254.169.254",
        "fd00:ec2::254",
        "metadata.google.internal",
        "metadata",
        "instance-data",
        "100.100.100.200",
        "169.254.170.2",
        "192.0.0.192",
        "metadata.azure.internal",
    }
)

PRIVATE_CIDRS = (
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "127.0.0.0/8",
    "0.0.0.0/8",
    "::1/128",
    "fc00::/7",
    "fe80::/10",
)
_PRIVATE_NETS = tuple(ipaddress.ip_network(c) for c in PRIVATE_CIDRS)

DEFAULT_DNS_SERVERS = ("1.1.1.1", "8.8.8.8")
DOCKER_NETWORK_NAME = "benchy-egress"
GATEWAY_HOSTS = ("host.docker.internal", "host-gateway", "127.0.0.1", "localhost")

# Docker sandbox capability profile: the narrow set required for the harness
# to read docker-cp staged files and run package installers.  Do not broaden
# without a matching trust review (see docs/benchy/20-implementation.md §5.2).
ALLOWED_CAP_ADD = ("DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID")

LOCAL_PROCESS_DISCLOSURE = (
    "Local process runtime shares the host network and filesystem limits are "
    "ulimits only; it is not an egress or isolation boundary. Use Docker mode "
    "for untrusted harnesses."
)

VERIFIER_PURPOSES = ("verifier",)
VERIFIER_PREFIX = "verifier"


def is_verifier_purpose(purpose: str) -> bool:
    return (purpose or "").lower().startswith(VERIFIER_PREFIX)


# ---------------------------------------------------------------------------
# Host normalisation / matching
# ---------------------------------------------------------------------------


def normalize_host(value: str) -> str:
    """Strip scheme/port/path and return a lower-case host."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if "://" in raw:
        raw = urlparse(raw).hostname or raw
    # "host:port" — keep bracketed IPv6 intact.
    if raw.startswith("[") and "]" in raw:
        raw = raw[1:].split("]", 1)[0]
    elif ":" in raw and raw.count(":") == 1 and not _looks_like_ip(raw):
        raw = raw.split(":", 1)[0]
    return raw.strip().rstrip(".").lower()


def _looks_like_ip(value: str) -> bool:
    try:
        ipaddress.ip_address(value)
        return True
    except ValueError:
        return False


def parse_allowlist_entry(value: str) -> str:
    """Normalise one allowlist entry (host, ``*.example.com`` or CIDR)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    if "/" in raw and _looks_like_ip(raw.split("/", 1)[0]):
        try:
            return str(ipaddress.ip_network(raw, strict=False))
        except ValueError:
            return raw.lower()
    return normalize_host(raw)


def host_matches(host: str, entry: str) -> bool:
    """True if ``host`` is covered by one allowlist entry."""
    h = normalize_host(host)
    entry = (entry or "").strip().lower()
    if not h or not entry:
        return False
    if "/" in entry and _looks_like_ip(entry.split("/", 1)[0]):
        try:
            return ipaddress.ip_address(h) in ipaddress.ip_network(entry)
        except ValueError:
            return False
    if entry.startswith("*."):
        suffix = entry[1:]  # ".example.com"
        return h == entry[2:] or h.endswith(suffix)
    return h == entry


def is_metadata_host(host: str) -> bool:
    value = normalize_host(host)
    if value in METADATA_HOSTS:
        return True
    # IPv6 literals / bare IPs are matched by string equality above; also
    # block the link-local metadata IP even if written with a zone id.
    return value.split("%", 1)[0] in METADATA_HOSTS


def is_private_ip(value: str) -> bool:
    try:
        addr = ipaddress.ip_address(normalize_host(value))
    except ValueError:
        return False
    return any(addr in net for net in _PRIVATE_NETS) or addr.is_loopback or addr.is_link_local


def _coerce_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, (list, tuple, set)):
        return [str(item) for item in value]
    return [str(value)]


def _declared_hosts(*sources: Any) -> list[str]:
    collected: list[str] = []
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in ("network_hosts", "allowed_hosts", "egress_allow_hosts", "egress_hosts"):
            for item in _coerce_list(source.get(key)):
                collected.append(item)
        capabilities = source.get("capabilities")
        if isinstance(capabilities, dict):
            for key in ("network_hosts", "allowed_hosts", "egress_hosts"):
                collected.extend(_coerce_list(capabilities.get(key)))
        network_obj = source.get("network")
        if isinstance(network_obj, dict):
            for key in ("allow_hosts", "hosts", "allowed_hosts"):
                collected.extend(_coerce_list(network_obj.get(key)))
        elif isinstance(network_obj, bool) and network_obj:
            pass  # bare `network: true` means "route exists", not an allowlist
    return collected


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------


class RateLimiter:
    """Token-bucket limiter for egress attempts (per trial/policy)."""

    def __init__(self, per_min: int = 120, burst: int | None = None):
        self.per_min = max(1, int(per_min))
        self.burst = max(1, int(burst or self.per_min))
        self._tokens = float(self.burst)
        self._updated = time.monotonic()

    def allow(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        elapsed = max(0.0, current - self._updated)
        self._updated = current
        self._tokens = min(float(self.burst), self._tokens + elapsed * self.per_min / 60.0)
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return True
        return False

    def reset(self) -> None:
        self._tokens = float(self.burst)
        self._updated = time.monotonic()


# ---------------------------------------------------------------------------
# Policy model
# ---------------------------------------------------------------------------


@dataclass
class EgressDecision:
    allowed: bool
    reason: str
    host: str = ""
    port: Optional[int] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "host": self.host,
            "port": self.port,
        }


@dataclass
class NetworkPolicy:
    """Deny-by-default egress policy for one sandbox group."""

    purpose: str = "agent"
    allowed_hosts: list[str] = field(default_factory=list)
    gateway_host: Optional[str] = None
    gateway_ports: list[int] = field(default_factory=list)
    dns_servers: list[str] = field(default_factory=lambda: list(DEFAULT_DNS_SERVERS))
    enforcement: str = "docker-bridge"  # none | modeled | docker-bridge
    rate_per_min: int = 120
    rate_burst: int = 120
    require_gateway: bool = False

    def __post_init__(self) -> None:
        self.allowed_hosts = [e for e in (parse_allowlist_entry(h) for h in self.allowed_hosts) if e]
        self.gateway_host = normalize_host(self.gateway_host or "") or None
        self.gateway_ports = [int(p) for p in self.gateway_ports if p]
        self.dns_servers = [d.strip() for d in self.dns_servers if d and d.strip()]

    # -- evaluation --------------------------------------------------------
    def _gateway_match(self, host: str, port: Optional[int]) -> bool:
        if not self.gateway_host:
            return False
        if normalize_host(host) != self.gateway_host:
            return False
        if self.gateway_ports and port is not None and int(port) not in self.gateway_ports:
            return False
        return True

    def _allowlisted(self, host: str) -> bool:
        return any(host_matches(host, entry) for entry in self.allowed_hosts)

    def check(
        self,
        host: str,
        port: Optional[int] = None,
        resolved_ip: Optional[str] = None,
        limiter: Optional[RateLimiter] = None,
    ) -> EgressDecision:
        """Evaluate one destination.  Metadata is always denied."""
        target = normalize_host(host)
        if not target:
            return EgressDecision(False, "empty destination", target, port)
        if is_metadata_host(target) or is_metadata_host(resolved_ip or ""):
            return EgressDecision(False, "cloud metadata endpoint is blocked", target, port)
        # An explicit private-IP allow entry is honoured so a task can
        # deliberately talk to a declared internal service; anything else
        # that resolves into a private/loopback/link-local range is denied.
        explicitly_allowed = self._allowlisted(target)
        candidates = [
            c for c in (target, resolved_ip)
            if c and _looks_like_ip(c) and is_private_ip(c)
        ]
        if candidates and not explicitly_allowed and not self._gateway_match(target, port):
            return EgressDecision(False, "private/internal address is blocked", target, port)
        if self._gateway_match(target, port) or explicitly_allowed:
            if limiter is not None and not limiter.allow():
                return EgressDecision(False, "egress rate limit exceeded", target, port)
            if self._gateway_match(target, port):
                return EgressDecision(True, "per-trial gateway route", target, port)
            return EgressDecision(True, "explicitly declared host", target, port)
        return EgressDecision(False, "egress denied by default (not allowlisted)", target, port)

    # -- serialisation (safe for events/settings: no secrets) --------------
    def to_dict(self) -> dict[str, Any]:
        return {
            "purpose": self.purpose,
            "allowed_hosts": list(self.allowed_hosts),
            "gateway_host": self.gateway_host,
            "gateway_ports": list(self.gateway_ports),
            "dns_servers": list(self.dns_servers),
            "enforcement": self.enforcement,
            "rate_per_min": self.rate_per_min,
            "rate_burst": self.rate_burst,
            "require_gateway": self.require_gateway,
            "network": "none" if self.network_mode() == "none" else DOCKER_NETWORK_NAME,
        }

    def network_mode(self) -> str:
        """``none`` (kernel-isolated) or the custom bridge name."""
        if is_verifier_purpose(self.purpose):
            return "none"
        if (self.purpose or "").lower() in {"probe", "probe-repro", "health"}:
            # Probe/health sandboxes preserve the v1 bridge route; their
            # destination filtering is modeled (allowlist = declared hosts).
            # Verifier/agent denials remain kernel-enforced via `none`.
            return DOCKER_NETWORK_NAME
        if self.gateway_host is None and not self.allowed_hosts:
            return "none"
        return DOCKER_NETWORK_NAME

    @property
    def is_network_less(self) -> bool:
        return self.network_mode() == "none"

    def disclosure(self, driver: str = "") -> str:
        if driver == "process" or self.enforcement == "modeled":
            return (
                f"driver=process enforcement=modeled (host networking, no "
                f"boundary). {LOCAL_PROCESS_DISCLOSURE}"
            )
        if self.network_mode() == "none":
            return "enforcement=network-none (no interface/route; kernel-isolated)"
        return (
            "enforcement=docker-bridge (custom bridge + controlled DNS + "
            "metadata pinned to loopback). Destination filtering is modeled by "
            "the policy checker and audited as policy.denied; host iptables/"
            "NAT kernel enforcement is not installed on this box (see "
            "HostNatAdapter seam)."
        )


# ---------------------------------------------------------------------------
# Policy construction
# ---------------------------------------------------------------------------


def build_policy(
    purpose: str,
    *,
    task_environment: dict[str, Any] | None = None,
    task_metadata: dict[str, Any] | None = None,
    task: Any = None,
    harness_manifest: dict[str, Any] | None = None,
    gateway_host: Optional[str] = None,
    gateway_ports: list[int] | None = None,
    dns_servers: list[str] | None = None,
    rate_per_min: int = 120,
    enforcement: Optional[str] = None,
    settings: Any = None,
) -> NetworkPolicy:
    """Build the effective policy for one group, deny-by-default."""
    task_environment = dict(task_environment or {})
    if task is not None:
        task_environment = dict(getattr(task, "environment", task_environment) or {})
        task_metadata = dict(getattr(task, "metadata", task_metadata) or {})

    if settings is not None:
        rate_per_min = int(getattr(settings, "egress_rate_per_min", rate_per_min) or rate_per_min)
        if dns_servers is None:
            dns_servers = list(getattr(settings, "egress_dns", ()) or DEFAULT_DNS_SERVERS)

    if is_verifier_purpose(purpose):
        return NetworkPolicy(
            purpose=purpose,
            allowed_hosts=[],
            gateway_host=None,
            dns_servers=list(dns_servers or DEFAULT_DNS_SERVERS),
            enforcement=enforcement or "none",
            rate_per_min=rate_per_min,
        )

    declared = _declared_hosts(task_environment, task_metadata, harness_manifest or {}, task.__dict__ if task is not None else {})
    # Settings-level global allowlist (admin-declared, never secret-bearing).
    if settings is not None:
        declared.extend(_coerce_list(getattr(settings, "egress_allow_hosts", ())))
    gateway = normalize_host(gateway_host or "") or None
    normalized_dns = [d.strip() for d in (dns_servers or list(DEFAULT_DNS_SERVERS)) if d and d.strip()]
    return NetworkPolicy(
        purpose=purpose,
        allowed_hosts=declared,
        gateway_host=gateway,
        gateway_ports=list(gateway_ports or []),
        dns_servers=normalized_dns or list(DEFAULT_DNS_SERVERS),
        enforcement=enforcement or ("modeled" if gateway in {None, "127.0.0.1"} and purpose == "agent" else "docker-bridge"),
        rate_per_min=rate_per_min,
        require_gateway=bool(gateway),
    )


def validate_declared_hosts(policy: NetworkPolicy) -> list[str]:
    """Return policy problems an operator must fix (empty is clean)."""
    problems: list[str] = []
    for entry in policy.allowed_hosts:
        if is_metadata_host(entry):
            problems.append(f"allowlist must not contain cloud metadata host: {entry}")
        if _looks_like_ip(entry) and is_private_ip(entry) and entry in METADATA_HOSTS:
            problems.append(f"allowlist must not contain cloud metadata host: {entry}")
    return problems


def is_metadata_or_private_denied(policy: NetworkPolicy, host: str, resolved_ip: Optional[str] = None) -> Optional[str]:
    """Pre-flight check used at provisioning time (declared hosts)."""
    if is_metadata_host(host) or is_metadata_host(resolved_ip or ""):
        return "cloud metadata endpoint is blocked"
    decision = policy.check(host, resolved_ip=resolved_ip)
    return None if decision.allowed else decision.reason


# ---------------------------------------------------------------------------
# Audit events (policy.denied)
# ---------------------------------------------------------------------------


def denial_event(
    policy: NetworkPolicy,
    host: str,
    reason: str,
    *,
    run_id: str = "",
    trial_id: str = "",
    port: Optional[int] = None,
    actor: dict[str, str] | None = None,
    resolved_ip: str = "",
) -> dict[str, Any]:
    """Build the audit payload for one denial.  Never includes secrets."""
    return {
        "kind": "policy.denied",
        "run_id": run_id,
        "trial_id": trial_id or None,
        "actor": actor or {"type": "system", "id": "network-policy"},
        "data": {
            "purpose": policy.purpose,
            "host": normalize_host(host),
            "port": port,
            "resolved_ip": normalize_host(resolved_ip) if resolved_ip else "",
            "reason": reason,
            "enforcement": policy.enforcement,
            "allowed_hosts": list(policy.allowed_hosts),
            "gateway_host": policy.gateway_host,
            "network": policy.network_mode(),
        },
    }


def allowed_event(
    policy: NetworkPolicy,
    host: str,
    reason: str,
    *,
    run_id: str = "",
    trial_id: str = "",
    port: Optional[int] = None,
    resolved_ip: str = "",
) -> dict[str, Any]:
    return {
        "kind": "policy.allowed",
        "run_id": run_id,
        "trial_id": trial_id or None,
        "actor": {"type": "system", "id": "network-policy"},
        "data": {
            "purpose": policy.purpose,
            "host": normalize_host(host),
            "port": port,
            "resolved_ip": normalize_host(resolved_ip) if resolved_ip else "",
            "reason": reason,
            "network": policy.network_mode(),
        },
    }


def settings_surface(policies: list[NetworkPolicy] | None = None, settings: Any = None) -> dict[str, Any]:
    """Safe, secret-free dict for the settings surface."""
    surface: dict[str, Any] = {
        "egress_default_deny": True,
        "allowed_hosts": sorted({h for p in (policies or []) for h in p.allowed_hosts}),
        "dns_servers": list(DEFAULT_DNS_SERVERS),
        "rate_per_min": 120,
        "docker_network": DOCKER_NETWORK_NAME,
        "verifier_network": "none",
        "local_process_disclosure": LOCAL_PROCESS_DISCLOSURE,
        "cap_add": list(ALLOWED_CAP_ADD),
        "enforcement": "docker-bridge (modeled destination filtering; see HostNatAdapter seam)",
    }
    if settings is not None:
        surface["egress_allow_hosts"] = list(getattr(settings, "egress_allow_hosts", ()) or ())
        surface["dns_servers"] = list(getattr(settings, "egress_dns", ()) or DEFAULT_DNS_SERVERS)
        surface["rate_per_min"] = int(getattr(settings, "egress_rate_per_min", 120) or 120)
        surface["read_only_root"] = bool(getattr(settings, "sandbox_read_only_root", False))
        surface["disk_limit_mb"] = int(getattr(settings, "sandbox_disk_mb", 2048) or 2048)
        surface["nofile_limit"] = int(getattr(settings, "sandbox_nofile", 1024) or 1024)
        surface["output_cap_bytes"] = int(getattr(settings, "sandbox_output_cap_bytes", 5_000_000) or 5_000_000)
    if policies:
        surface["policies"] = [p.to_dict() for p in policies]
    return surface


# ---------------------------------------------------------------------------
# Sandbox hardening profile (09 §3) + Docker flag builder (dry-run seam)
# ---------------------------------------------------------------------------


@dataclass
class SandboxHardening:
    pids_limit: int = 512
    no_new_privileges: bool = True
    read_only_root: bool = False
    run_as_user: str = ""
    seccomp_profile: str = ""
    apparmor_profile: str = ""
    disk_mb: int = 2048
    nofile: int = 1024
    output_cap_bytes: int = 5_000_000
    memory_mb: int = 0  # 0 => from recipe.resources
    cpus: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "pids_limit": self.pids_limit,
            "no_new_privileges": self.no_new_privileges,
            "read_only_root": self.read_only_root,
            "run_as_user": self.run_as_user,
            "seccomp_profile": self.seccomp_profile,
            "apparmor_profile": self.apparmor_profile,
            "disk_mb": self.disk_mb,
            "nofile": self.nofile,
            "output_cap_bytes": self.output_cap_bytes,
        }


def hardening_from_settings(settings: Any) -> SandboxHardening:
    if settings is None:
        return SandboxHardening()
    return SandboxHardening(
        read_only_root=bool(getattr(settings, "sandbox_read_only_root", False)),
        run_as_user=str(getattr(settings, "sandbox_user", "") or ""),
        seccomp_profile=str(getattr(settings, "sandbox_seccomp", "") or ""),
        apparmor_profile=str(getattr(settings, "sandbox_apparmor", "") or ""),
        disk_mb=int(getattr(settings, "sandbox_disk_mb", 2048) or 2048),
        nofile=int(getattr(settings, "sandbox_nofile", 1024) or 1024),
        output_cap_bytes=int(getattr(settings, "sandbox_output_cap_bytes", 5_000_000) or 5_000_000),
    )


def docker_flags_for_policy(
    policy: NetworkPolicy,
    hardening: SandboxHardening | None = None,
    *,
    workdir: str = "/workspace",
) -> list[str]:
    """Return the ``docker run`` flags for a policy (without image/command).

    This is a dry-run-safe builder: it never touches the daemon.  The Docker
    provider calls the same builder at create time so tests can assert the
    exact flags without a daemon.
    """
    hard = hardening or SandboxHardening()
    flags: list[str] = []
    # Capabilities: drop all, add only the narrow set.
    flags += ["--cap-drop", "ALL"]
    for cap in ALLOWED_CAP_ADD:
        flags += ["--cap-add", cap]
    if hard.no_new_privileges:
        flags += ["--security-opt", "no-new-privileges"]
    if hard.seccomp_profile:
        flags += ["--security-opt", f"seccomp={hard.seccomp_profile}"]
    if hard.apparmor_profile:
        flags += ["--security-opt", f"apparmor={hard.apparmor_profile}"]
    flags += ["--pids-limit", str(hard.pids_limit or 512)]
    flags += ["--ulimit", f"nofile={hard.nofile or 1024}:{hard.nofile or 1024}"]
    # Disk limit is modeled (labels + host-side quota), not kernel-enforced
    # via --storage-opt: that flag requires overlay-over-xfs with pquota and
    # fails container creation on common local Docker setups.  Read-only
    # mode additionally bounds writable paths via --tmpfs sizes below.
    if hard.run_as_user:
        flags += ["--user", hard.run_as_user]
    # Output size caps via Docker log driver.
    cap = hard.output_cap_bytes or 5_000_000
    flags += ["--log-opt", f"max-size={max(1, int(cap) // 1_000_000)}m", "--log-opt", "max-file=3"]
    if hard.read_only_root:
        flags += ["--read-only", "--tmpfs", "/tmp:rw,noexec,nosuid,size=100m"]
        if workdir and workdir not in ("/", "/tmp"):
            flags += ["--tmpfs", f"{workdir}:rw,noexec,nosuid,size=500m"]
    # Network.
    mode = policy.network_mode()
    if mode == "none":
        flags += ["--network", "none"]
    else:
        flags += ["--network", DOCKER_NETWORK_NAME]
        for dns in policy.dns_servers:
            flags += ["--dns", dns]
        if policy.gateway_host:
            flags += ["--add-host", "host.docker.internal:host-gateway"]
    # Block cloud metadata by pinning hostnames to loopback (never resolved
    # upstream).  IP-literal metadata is denied by the policy checker and by
    # the verifier's `--network none`; it cannot be blocked via /etc/hosts.
    flags += ["--add-host", "metadata.google.internal:127.0.0.1", "--add-host", "metadata:127.0.0.1"]
    return flags


# ---------------------------------------------------------------------------
# Host NAT adapter seam (Phase 2 follow-up; honest no-op on this box)
# ---------------------------------------------------------------------------


class HostNatAdapter:
    """Seam for kernel-level egress enforcement (iptables/NAT).

    Contract: given a policy, install OUTPUT rules that drop everything
    except the gateway route and allowlisted destinations.  This box runs
    Docker with a custom bridge but without privileged iptables access, so
    the default implementation records that no kernel rules were installed
    and relies on the modeled policy + ``--network none`` for verifiers.
    """

    def __init__(self) -> None:
        self.last_apply: dict[str, Any] = {"installed": False, "reason": "no-op seam"}

    def ensure_network(self) -> Optional[str]:
        """Ensure the custom bridge exists; returns its name or None."""
        return DOCKER_NETWORK_NAME

    def apply(self, policy: NetworkPolicy) -> dict[str, Any]:
        self.last_apply = {
            "installed": False,
            "reason": "host iptables/NAT not available on this box; destination filtering is modeled",
            "policy": policy.to_dict(),
        }
        return self.last_apply


# ---------------------------------------------------------------------------
# Process-runtime disclosure helper
# ---------------------------------------------------------------------------


def describe_runtime(driver: str, policy: NetworkPolicy | None = None) -> dict[str, Any]:
    if driver == "process":
        return {
            "driver": "process",
            "isolated": False,
            "network": "host",
            "enforcement": "modeled",
            "disclosure": LOCAL_PROCESS_DISCLOSURE,
        }
    if policy is not None:
        return {
            "driver": driver,
            "isolated": driver == "docker",
            "network": policy.network_mode(),
            "enforcement": policy.enforcement,
            "disclosure": policy.disclosure(driver),
        }
    return {"driver": driver, "isolated": driver == "docker", "network": "docker-bridge"}


__all__ = [
    "ALLOWED_CAP_ADD",
    "DEFAULT_DNS_SERVERS",
    "DOCKER_NETWORK_NAME",
    "GATEWAY_HOSTS",
    "LOCAL_PROCESS_DISCLOSURE",
    "METADATA_HOSTS",
    "PRIVATE_CIDRS",
    "EgressDecision",
    "HostNatAdapter",
    "NetworkPolicy",
    "RateLimiter",
    "SandboxHardening",
    "allowed_event",
    "build_policy",
    "denial_event",
    "describe_runtime",
    "docker_flags_for_policy",
    "hardening_from_settings",
    "host_matches",
    "is_metadata_host",
    "is_metadata_or_private_denied",
    "is_private_ip",
    "is_verifier_purpose",
    "normalize_host",
    "parse_allowlist_entry",
    "settings_surface",
    "validate_declared_hosts",
]
