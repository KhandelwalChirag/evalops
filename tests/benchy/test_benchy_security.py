from __future__ import annotations

import io
import ipaddress
import json
import logging
import os
import stat
import sys
from pathlib import Path

import pytest

from benchy.execution.base import SandboxError, safe_relative
from benchy.states import TrialState


def test_local_group_environment_has_no_host_secrets(settings, context, monkeypatch):
    monkeypatch.setenv("PRODUCTION_API_KEY", "should-never-enter-a-sandbox")
    group = context.groups.create(
        run_id="run_security",
        trial_id="trial_security",
        purpose="agent",
        recipe_id="rec_security",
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
        # The harness receives a placeholder, never a real key.
        assert env["BENCHY_SANDBOX"] == group.group_id
    finally:
        context.groups.destroy(group)


def test_path_escape_is_rejected():
    with pytest.raises(SandboxError):
        safe_relative("../etc/passwd")
    with pytest.raises(SandboxError):
        safe_relative("./a/../b")
    assert safe_relative("/workspace/a/b") == "a/b"
    assert safe_relative("./a/b") == "a/b"


def test_agent_and_verifier_use_distinct_fresh_groups(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=30)
    groups = context.store.list_groups(run.run_id)
    purposes = {g.purpose for g in groups}
    assert any("agent" in p for p in purposes)
    assert any("verifier" in p for p in purposes)
    agents = {g.group_id for g in groups if g.purpose == "agent"}
    verifiers = {g.group_id for g in groups if g.purpose.startswith("verifier")}
    assert agents and verifiers
    assert not (agents & verifiers)
    assert all(g.state == "DESTROYED" for g in groups)


def test_model_secret_reference_is_not_a_secret_value(context, frozen_harness, builtins, monkeypatch):
    from benchy.domain import ModelEndpoint, ModelInfo

    monkeypatch.setenv("BENCHY_KEY_VALUE", "real-key-value-1234567890")
    endpoint = ModelEndpoint(
        endpoint_id="mep_secret_test",
        project_id=context.project.project_id,
        provider="benchy-fake",
        base_url="fake://benchy",
        api_key_ref="env://BENCHY_KEY_VALUE",
        label="secret test",
        models=[ModelInfo(model_id="secret-model", label="fixture")],
        pricing={"known": True, "source": "manual", "input_per_1m": 1.0, "output_per_1m": 2.0},
    )
    context.store.save_endpoint(endpoint)
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=frozen_harness.manifest_id,
        arms=[{"benchmark_version_id": bmv.benchmark_version_id, "model_ids": ["mep_secret_test::secret-model"]}],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
    )
    payload = run.spec.to_dict()
    assert "real-key-value-1234567890" not in str(payload)
    assert payload["arms"][0]["model"]["api_key_ref"] == "env://BENCHY_KEY_VALUE"


def test_docker_provider_source_applies_security_profile():
    source = Path("evalops/exec/local_docker.py").read_text()
    assert "--cap-drop" in source
    assert "--security-opt" in source and "no-new-privileges" in source
    assert "--pids-limit" in source
    assert "metadata.google.internal" in source
    # No host mount is added by the provider.
    assert "--volume" not in source


def test_verifier_does_not_run_in_agent_group(context, run_factory):
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=30)
    groups = context.store.list_groups(run.run_id)
    verifier_groups = [g for g in groups if g.purpose.startswith("verifier")]
    assert verifier_groups
    for verifier in verifier_groups:
        # Group ids embed purpose but the stronger check is that every group is
        # separate and destroyed; no group is ever reused for two purposes.
        assert verifier.group_id not in {g.group_id for g in groups if g.purpose == "agent"}


def test_gc_removes_orphan_group_workdirs(context):
    from benchy.domain import SandboxGroupRecord

    record = SandboxGroupRecord(
        group_id="grp_orphan",
        run_id="run_gc",
        trial_id="trial_gc",
        recipe_id="rec_gc",
        node_id="node_local",
        purpose="agent",
        state="READY",
        driver=context.groups.driver,
    )
    context.store.save_group(record)
    root = context.settings.run_dir("run_gc") / "sandboxes" / "grp_orphan"
    root.mkdir(parents=True, exist_ok=True)
    (root / "junk").write_text("x")
    result = context.groups.gc()
    assert result["removed"] >= 1
    assert not root.exists()
    destroyed = [g for g in context.store.list_groups("run_gc") if g.group_id == "grp_orphan"][0]
    assert destroyed.state == "DESTROYED"


def test_probe_policies_get_the_docker_host_gateway_route(context):
    """Probe groups must route to the host gateway on every Docker engine.

    Docker Desktop advertises ``host.docker.internal``; a native Linux engine
    (GitHub Actions) advertises the egress bridge's IPAM gateway instead.  The
    guarantee is a non-loopback gateway route plus deny-by-default for every
    other private address and the ``--add-host`` flag, not one spelling of the
    host name.
    """
    from benchy.execution.factory import GroupManager
    from benchy.network_policy import docker_flags_for_policy

    groups = GroupManager(context.settings, context.store, runtime="docker")
    for purpose in ("probe", "probe-repro"):
        policy, _ = groups._policy_for(
            purpose=purpose,
            environment={"base_image": "python:3.12-slim", "workdir": "/workspace"},
        )
        host = policy.gateway_host
        assert host, f"{purpose} group lost its host gateway route"
        if host != "host.docker.internal":
            # A native engine exposes the host as the egress bridge gateway, a
            # private address reachable from the container's own network.
            addr = ipaddress.ip_address(host)
            assert addr.is_private, host
            assert not addr.is_loopback, host
            assert not addr.is_unspecified, host
            assert not addr.is_link_local, host
        # Only the gateway route is permitted; any other private address is
        # denied by default.  ``check(policy.gateway_host)`` would be tautological
        # here: ``_gateway_match`` short-circuits on its own gateway host.
        assert policy.check("10.0.0.5").allowed is False
        assert policy.network_mode() == "benchy-egress"
        flags = docker_flags_for_policy(policy)
        assert "--add-host" in flags
        assert "host.docker.internal:host-gateway" in flags


def test_gateway_bind_tracks_the_docker_engine_shape(context, monkeypatch):
    """Docker Desktop gets the DNS name; a native engine gets the bridge IP."""
    import subprocess

    import benchy.execution.factory as factory

    class _Result:
        def __init__(self, stdout: str):
            self.returncode = 0
            self.stdout = stdout
            self.stderr = ""

    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        argv = list(cmd) if isinstance(cmd, (list, tuple)) else []
        if argv[:2] == ["docker", "info"]:
            return _Result("Docker Desktop 4.34\n" if desktop else "Ubuntu 22.04.4 LTS\n")
        if argv[:3] == ["docker", "network", "inspect"]:
            return _Result("172.18.0.1\n")
        return real_run(cmd, *args, **kwargs)

    for desktop, expected in (
        (True, "host.docker.internal"),
        (False, "172.18.0.1"),
    ):
        monkeypatch.setattr(factory.subprocess, "run", fake_run)
        bind, advertise = factory.GroupManager(
            context.settings, context.store, runtime="docker"
        ).gateway_bind()
        assert bind == "0.0.0.0"
        assert advertise == expected


# ---------------------------------------------------------------------------
# OSS-011: key storage, redaction, verifier network-none, no telemetry
# ---------------------------------------------------------------------------


def test_secret_file_is_0600_and_reads_tighten_loose_modes(tmp_path):
    from benchy.secrets import read_secret_file, resolve_secret_file, write_secret_file

    home = tmp_path / "home"
    path = write_secret_file("secrets/setup/s1.key", "sk-local-secret-value", home=home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert read_secret_file("secrets/setup/s1.key", home=home) == "sk-local-secret-value"

    os.chmod(path, 0o644)
    assert resolve_secret_file("secrets/setup/s1.key", home=home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_secret_file_rejects_escape_and_symlink(tmp_path):
    from benchy.errors import SecretError
    from benchy.secrets import resolve_secret_file, write_secret_file

    home = tmp_path / "home"
    home.mkdir()
    with pytest.raises(SecretError):
        resolve_secret_file("../outside.key", home=home)
    with pytest.raises(SecretError):
        write_secret_file("../outside.key", "x", home=home)

    outside = tmp_path / "outside.key"
    outside.write_text("outside-secret", encoding="utf-8")
    link = home / "link.key"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable on this platform")
    with pytest.raises(SecretError):
        resolve_secret_file("link.key", home=home)


def test_secret_reference_validation_rejects_raw_keys():
    from benchy.errors import SecretError
    from benchy.secrets import validate_secret_ref

    assert validate_secret_ref("env://OPENROUTER_API_KEY") == "env://OPENROUTER_API_KEY"
    assert validate_secret_ref("secret-file://secrets/setup/a.key")
    assert validate_secret_ref("keyring://benchy/openrouter")
    assert validate_secret_ref("") == ""
    for bad in (
        "sk-" + "a" * 40,
        "ghp_" + "b" * 36,
        "vault://benchy/key",
        "env://not a name",
        "secret-file://../etc/passwd",
        "keyring://missing-user",
    ):
        with pytest.raises(SecretError):
            validate_secret_ref(bad)


def test_keyring_is_optional_and_fails_honestly(monkeypatch):
    import benchy.secrets as secrets

    monkeypatch.setitem(sys.modules, "keyring", None)
    assert secrets.keyring_available() is False
    assert secrets.describe_keyring()["plaintext_fallback"] is False
    from benchy.errors import SecretError

    with pytest.raises(SecretError, match="keyring"):
        secrets.read_keyring("benchy/openrouter")
    with pytest.raises(SecretError, match="keyring"):
        secrets.resolve_secret_ref("keyring://benchy/openrouter")


def test_settings_resolves_all_reference_kinds_without_persisting_values(settings, monkeypatch):
    from benchy.secrets import write_secret_file

    monkeypatch.setenv("BENCHY_SECURITY_TEST_KEY", "env-secret-value")
    assert settings.api_key_for("env://BENCHY_SECURITY_TEST_KEY") == "env-secret-value"
    assert settings.api_key_for("secret://BENCHY_SECURITY_TEST_KEY") == "env-secret-value"
    write_secret_file("secrets/setup/keyring-alternative.key", "file-secret-value", home=settings.home)
    assert (
        settings.api_key_for("secret-file://secrets/setup/keyring-alternative.key")
        == "file-secret-value"
    )
    # Raw values and unknown schemes resolve to "" (not to the raw input).
    assert settings.api_key_for("sk-" + "z" * 40) == ""
    assert settings.api_key_for("vault://secret/key") == ""


def test_endpoint_rejects_a_raw_key_and_never_stores_it(api_client):
    raw = "sk-" + "q" * 40
    response = api_client.post(
        "/api/v1/endpoints",
        json={
            "provider": "openai-compatible",
            "base_url": "https://example.invalid/v1",
            "api_key_ref": raw,
            "model_id": "m1",
        },
    )
    assert response.status_code == 400
    assert raw not in response.text
    endpoints = api_client.get("/api/v1/endpoints").json()["items"]
    assert all(raw not in json.dumps(endpoint) for endpoint in endpoints)


def test_api_never_returns_a_resolved_key(api_client, monkeypatch):
    secret = "sk-live-" + "R" * 30
    monkeypatch.setenv("BENCHY_SECURITY_KEY", secret)
    created = api_client.post(
        "/api/v1/endpoints",
        json={
            "provider": "openai-compatible",
            "base_url": "https://example.invalid/v1",
            "api_key_ref": "env://BENCHY_SECURITY_KEY",
            "model_id": "security-model",
            "pricing": {"known": False},
        },
    )
    assert created.status_code == 201, created.text
    for path in ("/api/v1/endpoints", "/api/v1/models", "/api/v1/settings"):
        response = api_client.get(path)
        assert response.status_code == 200
        assert secret not in response.text, path
    assert created.json()["api_key_ref"] == "env://BENCHY_SECURITY_KEY"


def test_json_logs_redact_credentials_and_free_text_tokens():
    from benchy.observability import JsonFormatter, get_logger, log_event

    secret = "sk-" + "L" * 30
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = get_logger("benchy-test-redaction")
    logger.handlers = [handler]
    logger.propagate = False
    log_event(
        logger,
        "gateway call",
        authorization=f"Bearer {secret}",
        api_key=secret,
        nested={"access_token": secret, "safe": "visible"},
        detail=f"upstream rejected {secret}",
    )
    emitted = stream.getvalue()
    assert secret not in emitted
    assert "***" in emitted
    payload = json.loads(emitted)
    assert payload["fields"]["benchy_api_key"] == "***"
    assert payload["fields"]["benchy_nested"]["safe"] == "visible"
    assert "visible" not in payload["message"]


def test_verifier_network_policy_stays_none_with_declared_hosts(context):
    """Even a task/harness that declares hosts cannot give a verifier a route."""
    from benchy.execution.factory import GroupManager
    from benchy.network_policy import docker_flags_for_policy

    groups = GroupManager(context.settings, context.store, runtime="docker")
    policy, _ = groups._policy_for(
        purpose="verifier-2",
        environment={
            "base_image": "python:3.12-slim",
            "workdir": "/workspace",
            "network_hosts": ["pypi.org", "github.com"],
        },
        task_metadata={"network_hosts": ["api.example.com"]},
        harness_manifest={"capabilities": {"network_hosts": ["example.org"]}},
    )
    assert policy.network_mode() == "none"
    assert policy.gateway_host is None
    assert policy.allowed_hosts == []
    for host in ("pypi.org", "github.com", "api.example.com", "127.0.0.1"):
        assert policy.check(host).allowed is False, host

    flags = docker_flags_for_policy(policy)
    assert flags[flags.index("--network") + 1] == "none"
    assert "host.docker.internal:host-gateway" not in flags
    assert "--dns" not in flags
    # Metadata hostnames are still pinned; that is harmless without a network.
    assert "metadata.google.internal:127.0.0.1" in " ".join(flags)


def test_runtime_verifier_groups_record_network_none(context, run_factory):
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=30)
    verifier_groups = [
        group
        for group in context.store.list_groups(run.run_id)
        if group.purpose.startswith("verifier")
    ]
    assert verifier_groups
    for group in verifier_groups:
        policy = (group.stats or {}).get("network_policy") or {}
        assert policy.get("network") == "none", group.group_id
        assert policy.get("gateway_host") is None
        assert policy.get("allowed_hosts") == []


def test_no_telemetry_by_default(monkeypatch):
    from benchy.observability import ObservabilityConfig, Tracer, install_otel

    monkeypatch.delenv("BENCHY_OTEL_ENABLED", raising=False)
    cfg = ObservabilityConfig.from_env({})
    assert cfg.enabled is False
    assert Tracer(cfg).snapshot_spans() == []
    assert install_otel()["status"] == "disabled"


def test_web_and_control_plane_have_no_analytics_client():
    root = Path(__file__).resolve().parents[2]
    markers = (
        "posthog",
        "segment.com",
        "mixpanel",
        "google-analytics",
        "googletagmanager",
        "sentry.io",
        "amplitude",
        "plausible.io",
        "umami",
        "hotjar",
        "fullstory",
        "datadoghq",
    )
    scanned = 0
    for directory in (root / "benchy" / "web", root / "benchy"):
        for path in directory.rglob("*"):
            if not path.is_file() or path.suffix.lower() not in {
                ".js", ".html", ".css", ".py", ".ts",
            }:
                continue
            if path.name == "observability.py" or path.name == "supply_chain.py":
                # These mention telemetry *policy* and audit vocabulary only.
                continue
            text = path.read_text(encoding="utf-8", errors="ignore").lower()
            scanned += 1
            for marker in markers:
                assert marker not in text, f"{marker} appears in {path}"
    assert scanned > 20


def test_settings_surface_reports_telemetry_off_and_key_store(api_client):
    settings = api_client.get("/api/v1/settings").json()
    assert settings["telemetry"]["enabled"] is False
    assert settings["telemetry"]["exporter"] == "none"
    assert settings["key_store"]["plaintext_fallback"] is False
    assert settings["http_security"]["csrf_enabled"] is True
    assert settings["http_security"]["session_secret_configured"] is False
    assert "session_secret" not in settings["http_security"]
