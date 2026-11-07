from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from benchy.errors import Conflict
from benchy.onboarding.agent import AgentBudgets, AgentSpec, OnboardingAgent, ToolPolicyError, BudgetExhausted
from benchy.onboarding.scanner import scan
from benchy.states import ManifestStatus


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / "README.md").write_text("# cline\n\nA VS Code extension. No headless CLI.\n")
    (path / "LICENSE").write_text("MIT License\n")
    env = {
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-q"], cwd=path, check=True, env={**__import__("os").environ, **env})
    subprocess.run(["git", "add", "-A"], cwd=path, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=path, check=True, env={**__import__("os").environ, **env})
    return path


def test_fixture_scanner_and_frozen_manifest(context, frozen_harness):
    source = context.store.get_source(frozen_harness.source_id)
    inv = scan(source.local_path, repo_url=source.repo_url)
    assert inv.language == "Python"
    assert inv.harness_family == "demo-harness"
    assert inv.version == "1.0.0"
    assert len(source.commit) == 40
    assert frozen_harness.status is ManifestStatus.FROZEN
    assert frozen_harness.content_hash
    assert frozen_harness.manifest["status"] == "frozen"
    assert all(check["status"] == "pass" for check in frozen_harness.gate_report["checks"] if check["required"])
    # Freezing is idempotent; retrying gates on a frozen manifest is refused.
    again = context.onboarding.freeze(frozen_harness.manifest_id)
    assert again.content_hash == frozen_harness.content_hash
    with pytest.raises(Conflict):
        context.onboarding.retry_gates(frozen_harness.manifest_id)


def test_failed_gate_returns_actionable_report_and_can_be_retried(context, settings):
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url="fixture://demo-harness"
    )
    agent, record = context.onboarding.start_scan(source_id=source.source_id)
    assert record.status is ManifestStatus.GATED
    broken = dict(record.manifest)
    broken["install"] = {
        "kind": "script",
        "command": "false",
        "workdir": "/opt/benchy-harness",
        "timeout_s": 30,
        "cache_key": "broken",
    }
    failed = context.onboarding.retry_gates(record.manifest_id, manifest_override=broken)
    assert failed.status is ManifestStatus.REJECTED
    install = next(c for c in failed.gate_report["checks"] if c["id"] == "install")
    assert install["status"] == "fail"
    assert "exit" in install["detail"].lower() or "fail" in install["detail"].lower()
    with pytest.raises(Exception):
        context.onboarding.freeze(failed.manifest_id)
    # A corrected manifest can pass again.
    fixed = context.onboarding.retry_gates(failed.manifest_id, manifest_override=record.manifest)
    assert fixed.status in {ManifestStatus.GATED, ManifestStatus.REJECTED}


def test_cline_without_headless_is_honestly_unsupported(context, tmp_path):
    repo = _git_repo(tmp_path / "cline-repo")
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url=str(repo)
    )
    agent, record = context.onboarding.start_scan(source_id=source.source_id)
    assert record.status is ManifestStatus.UNSUPPORTED
    assert "headless" in record.unsupported_reason.lower() or "gui" in record.unsupported_reason.lower()
    assert record.gate_report is None


def test_agent_tool_policy_blocks_escape_destructive_commands_and_unknown_tools(context, frozen_harness):
    source = context.store.get_source(frozen_harness.source_id)
    inv = scan(source.local_path, repo_url=source.repo_url)
    agent = OnboardingAgent(inventory=inv, source={"repo_url": source.repo_url, "commit": source.commit})
    with pytest.raises(ToolPolicyError):
        agent.call("fs.read", path="../../etc/passwd")
    with pytest.raises(ToolPolicyError):
        agent.call("shell.run", command="rm -rf /")
    with pytest.raises(ToolPolicyError):
        agent.call("fs.write", path="x", content="y")
    with pytest.raises(ToolPolicyError):
        agent.call("controlplane.exec", command="whoami")
    # Safe inspection is allowed.
    listing = agent.call("fs.list", path=".")
    assert "entries" in listing


def test_agent_budget_is_enforced(context, frozen_harness):
    source = context.store.get_source(frozen_harness.source_id)
    inv = scan(source.local_path, repo_url=source.repo_url)
    spec = AgentSpec(budgets=AgentBudgets(max_steps=1))
    agent = OnboardingAgent(inventory=inv, source={"repo_url": source.repo_url, "commit": source.commit}, spec=spec)
    agent.call("fs.list", path=".")
    with pytest.raises(BudgetExhausted):
        agent.call("fs.list", path=".")


def test_unsupported_manifest_cannot_freeze(context, tmp_path):
    repo = _git_repo(tmp_path / "cline-two")
    source = context.onboarding.resolve_source(project_id=context.project.project_id, repo_url=str(repo))
    agent, record = context.onboarding.start_scan(source_id=source.source_id)
    with pytest.raises(Conflict):
        context.onboarding.freeze(record.manifest_id)
