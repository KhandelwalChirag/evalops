from __future__ import annotations

import os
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
    """The smoke gateway advertises host.docker.internal; probes must route too."""
    from benchy.execution.factory import GroupManager
    from benchy.network_policy import docker_flags_for_policy

    groups = GroupManager(context.settings, context.store, runtime="docker")
    for purpose in ("probe", "probe-repro"):
        policy, _ = groups._policy_for(
            purpose=purpose,
            environment={"base_image": "python:3.12-slim", "workdir": "/workspace"},
        )
        assert policy.gateway_host == "host.docker.internal"
        assert policy.network_mode() == "benchy-egress"
        flags = docker_flags_for_policy(policy)
        assert "--add-host" in flags
        assert "host.docker.internal:host-gateway" in flags
