"""Egress allowlist + sandbox hardening acceptance tests (Phase 2, Track S).

Normative source: docs/benchy/09-security-and-isolation.md §3 (sandbox),
§5 (network/egress), §9 (audit) and docs/benchy/07-execution-and-scheduling.md
§2.1 (no host network by default, labels).

Honest scope: verifier ``--network none`` and Docker capability/resource
flags are kernel-enforced.  Destination filtering for routed agent traffic
is modeled by the policy checker and audited as ``policy.denied`` events;
host iptables/NAT kernel enforcement is a documented seam
(:class:`benchy.network_policy.HostNatAdapter`), not silently claimed.
The local process runtime shares the host network by definition.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from benchy.config import Settings
from benchy.execution.base import SandboxError
from benchy.network_policy import (
    ALLOWED_CAP_ADD,
    DOCKER_NETWORK_NAME,
    LOCAL_PROCESS_DISCLOSURE,
    RateLimiter,
    SandboxHardening,
    build_policy,
    denial_event,
    describe_runtime,
    docker_flags_for_policy,
    host_matches,
    is_metadata_host,
    is_private_ip,
    normalize_host,
    settings_surface,
    validate_declared_hosts,
)


# -- deny-by-default unit tests ---------------------------------------------


def test_egress_denied_by_default_without_allowlist():
    policy = build_policy("agent", gateway_host="host.docker.internal")
    assert policy.check("evil.example.com").allowed is False
    assert policy.check("evil.example.com").reason.startswith("egress denied")
    assert policy.check("google.com").allowed is False
    assert policy.check("").allowed is False


def test_no_gateway_and_no_hosts_is_network_less():
    policy = build_policy("agent")
    assert policy.gateway_host is None
    assert policy.allowed_hosts == []
    assert policy.network_mode() == "none"
    assert policy.is_network_less is True


def test_gateway_route_is_allowed():
    policy = build_policy("agent", gateway_host="host.docker.internal")
    decision = policy.check("host.docker.internal")
    assert decision.allowed is True
    assert "gateway" in decision.reason


def test_process_gateway_loopback_allowed_but_other_private_denied():
    policy = build_policy("agent", gateway_host="127.0.0.1")
    assert policy.check("127.0.0.1").allowed is True
    assert policy.check("192.168.1.1").allowed is False
    assert policy.check("10.0.0.5").allowed is False


def test_declared_hosts_allowed_undeclared_denied():
    policy = build_policy(
        "agent",
        gateway_host="host.docker.internal",
        task_environment={"network_hosts": ["pypi.org"]},
    )
    assert policy.check("pypi.org").allowed is True
    assert policy.check("github.com").allowed is False


def test_harness_manifest_hosts_are_attached():
    policy = build_policy(
        "agent",
        gateway_host="host.docker.internal",
        harness_manifest={"capabilities": {"network_hosts": ["api.example.com"]}},
    )
    assert policy.check("api.example.com").allowed is True
    assert policy.check("other.example.com").allowed is False


def test_wildcard_allowlist_suffix_match():
    assert host_matches("foo.example.com", "*.example.com") is True
    assert host_matches("example.com", "*.example.com") is True
    assert host_matches("notexample.com", "*.example.com") is False
    assert normalize_host("https://PyPI.org:443/path") == "pypi.org"


def test_rate_limit_denies_burst():
    policy = build_policy("agent", task_environment={"network_hosts": ["pypi.org"]})
    limiter = RateLimiter(per_min=1, burst=1)
    assert policy.check("pypi.org", limiter=limiter).allowed is True
    assert policy.check("pypi.org", limiter=limiter).allowed is False


# -- metadata + private ranges ------------------------------------------------


def test_cloud_metadata_hosts_blocked():
    policy = build_policy(
        "agent",
        gateway_host="host.docker.internal",
        task_environment={"network_hosts": ["pypi.org"]},
    )
    for host in (
        "169.254.169.254",
        "fd00:ec2::254",
        "metadata.google.internal",
        "metadata",
        "100.100.100.200",
    ):
        decision = policy.check(host)
        assert decision.allowed is False, host
        assert "metadata" in decision.reason, host


def test_metadata_blocked_even_when_allowlisted():
    policy = build_policy(
        "agent",
        task_environment={"network_hosts": ["169.254.169.254", "pypi.org"]},
    )
    assert policy.check("169.254.169.254").allowed is False

    # Resolved-IP rebinding must not launder a public name into metadata.
    public = build_policy("agent", task_environment={"network_hosts": ["pypi.org"]})
    assert public.check("pypi.org", resolved_ip="169.254.169.254").allowed is False
    assert public.check("pypi.org", resolved_ip="fd00:ec2::254").allowed is False


def test_private_and_internal_ranges_blocked_unless_declared():
    assert is_private_ip("10.0.0.1") is True
    assert is_private_ip("172.16.5.5") is True
    assert is_private_ip("192.168.0.10") is True
    assert is_private_ip("169.254.1.1") is True
    assert is_private_ip("8.8.8.8") is False

    policy = build_policy("agent", gateway_host="host.docker.internal")
    for host in ("10.0.0.5", "192.168.1.1", "172.16.0.1"):
        decision = policy.check(host)
        assert decision.allowed is False, host
        assert "private" in decision.reason, host

    declared = build_policy("agent", task_environment={"network_hosts": ["10.0.0.5"]})
    assert declared.check("10.0.0.5").allowed is True


def test_validate_declared_hosts_rejects_metadata():
    policy = build_policy("agent", task_environment={"network_hosts": ["pypi.org"]})
    assert validate_declared_hosts(policy) == []
    bad = build_policy("agent", task_environment={"network_hosts": ["169.254.169.254"]})
    assert validate_declared_hosts(bad) != []


def test_is_metadata_helper():
    assert is_metadata_host("169.254.169.254") is True
    assert is_metadata_host("metadata.google.internal") is True
    assert is_metadata_host("pypi.org") is False


# -- verifier stays network-less ---------------------------------------------


def test_verifier_has_no_gateway_and_no_allowlist():
    policy = build_policy("verifier-1", gateway_host="host.docker.internal")
    assert policy.gateway_host is None
    assert policy.allowed_hosts == []
    assert policy.network_mode() == "none"
    assert policy.is_network_less is True
    # Even a previously allowed host is denied without the agent route.
    assert policy.check("pypi.org").allowed is False
    assert policy.check("host.docker.internal").allowed is False


def test_verifier_docker_flags_are_network_less():
    from evalops.core.recipe import Recipe
    from evalops.exec.local_docker import docker_run_flags

    recipe = Recipe(recipe_id="v", base_image="python:3.12-slim", network=True)
    policy = build_policy("verifier-1")
    flags = docker_run_flags(
        recipe, "verifier-1", sandbox_id="benchy-verifier-1",
        network_policy=policy, bridge_ready=False,
    )
    assert "--network" in flags
    assert flags[flags.index("--network") + 1] == "none"
    assert "host.docker.internal:host-gateway" not in flags
    assert "--dns" not in flags


def test_docker_source_applies_egress_policy():
    source = Path("evalops/exec/local_docker.py").read_text()
    assert DOCKER_NETWORK_NAME in source or "benchy-egress" in source
    assert "--network" in source
    assert "--dns" in source
    assert "metadata.google.internal" in source
    assert "--volume" not in source


# -- sandbox hardening flags -------------------------------------------------


def test_docker_flags_hardening_agent_gateway_only_contract():
    policy = build_policy("agent", gateway_host="host.docker.internal")
    flags = docker_flags_for_policy(policy)
    assert "--network" in flags and flags[flags.index("--network") + 1] == DOCKER_NETWORK_NAME
    assert "--dns" in flags
    assert "host.docker.internal:host-gateway" in flags
    # Metadata hostnames pinned to loopback.
    text = " ".join(flags)
    assert "metadata.google.internal:127.0.0.1" in text
    assert "metadata:127.0.0.1" in text


def test_cap_set_is_narrow_and_not_broadened():
    assert set(ALLOWED_CAP_ADD) == {"DAC_OVERRIDE", "CHOWN", "FOWNER", "SETUID", "SETGID"}
    policy = build_policy("agent", gateway_host="host.docker.internal")
    flags = docker_flags_for_policy(policy)
    caps = [flags[i + 1] for i, f in enumerate(flags) if f == "--cap-add"]
    assert set(caps) == set(ALLOWED_CAP_ADD)
    assert any(f == "--cap-drop" and flags[i + 1] == "ALL" for i, f in enumerate(flags))


def test_sandbox_limits_and_output_caps_present():
    policy = build_policy("agent", gateway_host="host.docker.internal")
    hard = SandboxHardening(disk_mb=1024, nofile=512)
    flags = docker_flags_for_policy(policy, hard)
    text = " ".join(flags)
    assert "--pids-limit" in text
    assert "nofile=512:512" in text
    # Disk is modeled (hardening record + labels), never --storage-opt:
    # that flag aborts container creation on common local Docker setups.
    assert hard.disk_mb == 1024
    assert "--storage-opt" not in flags
    assert "max-size" in text and "max-file=3" in text
    assert "no-new-privileges" in text


def test_sandbox_hardening_opt_ins_are_dry_run_flags():
    policy = build_policy("agent", gateway_host="host.docker.internal")
    hard = SandboxHardening(
        read_only_root=True, run_as_user="1000:1000",
        seccomp_profile="runtime/default", apparmor_profile="benchy-default",
    )
    flags = docker_flags_for_policy(policy, hard, workdir="/workspace")
    assert "--read-only" in flags
    assert "--user" in flags and "1000:1000" in flags
    assert "--tmpfs" in flags
    assert any("seccomp=runtime/default" in f for f in flags)
    assert any("apparmor=benchy-default" in f for f in flags)


def test_hardening_defaults_preserve_v1(tmp_path):
    settings = Settings.load(tmp_path / "home")
    assert settings.sandbox_read_only_root is False
    assert settings.sandbox_user == ""
    assert settings.sandbox_seccomp == ""
    assert settings.sandbox_apparmor == ""
    assert settings.egress_allow_hosts == ()
    assert settings.sandbox_disk_mb == 2048
    assert settings.sandbox_nofile == 1024


def test_v1_docker_path_without_policy_is_unchanged():
    from evalops.core.recipe import Recipe
    from evalops.exec.local_docker import docker_run_flags

    recipe = Recipe(recipe_id="t", base_image="python:3.12-slim", network=False)
    flags = docker_run_flags(recipe, "agent", sandbox_id="x", network_policy=None)
    assert flags[flags.index("--network") + 1] == "none"

    online = Recipe(recipe_id="t2", base_image="python:3.12-slim", network=True)
    flags = docker_run_flags(online, "agent", sandbox_id="x", network_policy=None)
    assert "host.docker.internal:host-gateway" in flags


# -- local process disclosure / no-secret-leakage -----------------------------


def test_local_process_runtime_discloses_no_boundary():
    description = describe_runtime("process")
    assert description["isolated"] is False
    assert description["network"] == "host"
    assert description["enforcement"] == "modeled"
    assert LOCAL_PROCESS_DISCLOSURE in description["disclosure"]

    from benchy.execution.base import LocalGroup

    assert LocalGroup.driver == "process"
    assert "no boundary" in LocalGroup.network_enforcement
    assert LOCAL_PROCESS_DISCLOSURE == LocalGroup.network_disclosure


def test_no_secret_leakage_in_policy_surface(settings, monkeypatch):
    monkeypatch.setenv("PRODUCTION_API_KEY", "super-secret-should-not-leak")
    policy = build_policy("agent", gateway_host="host.docker.internal", settings=settings)
    denial = denial_event(policy, "evil.example.com", "denied by default", run_id="r1")
    surface = settings_surface([policy], settings=settings)
    blob = str(policy.to_dict()) + str(denial) + str(surface)
    assert "super-secret-should-not-leak" not in blob
    assert "PRODUCTION_API_KEY" not in blob


def test_local_group_environment_has_no_host_secrets(settings, context, monkeypatch):
    monkeypatch.setenv("PRODUCTION_API_KEY", "should-never-enter-a-sandbox")
    group = context.groups.create(
        run_id="run_egress",
        trial_id="trial_egress",
        purpose="agent",
        recipe_id="rec_egress",
        environment={"base_image": "python:3.12-slim", "workdir": "/workspace"},
        resources={"cpus": 1, "memory_mb": 512, "timeout_s": 30},
        seed_files={},
    )
    try:
        env = group._base_env()
        assert "PRODUCTION_API_KEY" not in env
        assert "should-never-enter-a-sandbox" not in str(env)
        result = group.exec("env", timeout=10)
        assert "should-never-enter-a-sandbox" not in result.combined()
    finally:
        context.groups.destroy(group)


def test_settings_surface_has_no_secrets_and_declares_verifier_none(settings):
    policy = build_policy("agent", gateway_host="host.docker.internal", settings=settings)
    surface = settings_surface([policy], settings=settings)
    assert surface["verifier_network"] == "none"
    assert surface["docker_network"] == DOCKER_NETWORK_NAME
    assert surface["egress_default_deny"] is True
    assert "api_key" not in str(surface).lower()


# -- denial auditing via GroupManager ----------------------------------------


def test_policy_denial_emits_event_via_group_manager(context):
    policy = build_policy("agent", gateway_host="127.0.0.1")
    decision = context.groups.check_egress(
        policy, "evil.example.com", run_id="run_egress_audit", trial_id="trial_x",
    )
    assert decision.allowed is False
    events = context.store.list_events("run_egress_audit", kind="policy.denied")
    assert len(events) == 1
    assert events[0].data["host"] == "evil.example.com"
    assert "secret" not in str(events[0].data).lower()


def test_allowed_check_does_not_emit_denial(context):
    policy = build_policy("agent", gateway_host="127.0.0.1")
    decision = context.groups.check_egress(
        policy, "127.0.0.1", run_id="run_egress_allow", trial_id="trial_x",
    )
    assert decision.allowed is True
    assert context.store.list_events("run_egress_allow", kind="policy.denied") == []


def test_declaring_metadata_host_fails_closed_with_policy_denied(context):
    with pytest.raises(SandboxError, match="egress policy"):
        context.groups.create(
            run_id="run_meta",
            trial_id="trial_meta",
            purpose="agent",
            recipe_id="rec_meta",
            environment={
                "base_image": "python:3.12-slim",
                "workdir": "/workspace",
                "network_hosts": ["169.254.169.254"],
            },
            resources={"cpus": 1, "memory_mb": 512, "timeout_s": 30},
            seed_files={},
        )
    events = context.store.list_events("run_meta", kind="policy.denied")
    assert len(events) >= 1
    assert "metadata" in str(events[0].data).lower()


# -- fake/integration: demo path still governed ------------------------------


def test_demo_trial_carries_network_policy(context, run_factory):
    """The demo path (process driver, no external hosts) is policy-governed.

    No real networking is attempted: the fixture model is reached only
    through the per-trial gateway (``127.0.0.1`` in process mode), which is
    the one automatic gateway-route allowance.  External hosts stay denied.
    """
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=30)
    groups = context.store.list_groups(run.run_id)
    assert groups
    for group in groups:
        policy = (group.stats or {}).get("network_policy")
        assert policy is not None, group.group_id
        assert policy["gateway_host"] in {None, "127.0.0.1", "host.docker.internal"}
        assert "network" in policy
    events = context.store.list_events(run.run_id, kind="sandbox.created")
    assert events
    assert any((e.data.get("network_policy") or {}) for e in events)
    # Process groups disclose the modeled enforcement explicitly.
    dispositions = {(g.stats or {}).get("enforcement", "") for g in groups}
    assert dispositions <= {"modeled", "none", "docker-bridge"}
    disclosures = [(g.stats or {}).get("disclosure", "") for g in groups]
    assert any(LOCAL_PROCESS_DISCLOSURE in d or "network" in d.lower() for d in disclosures)
