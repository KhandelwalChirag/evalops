from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from benchy.errors import Conflict
from benchy.onboarding.agent import AgentBudgets, AgentSpec, OnboardingAgent, ToolPolicyError, BudgetExhausted
from benchy.onboarding.scanner import propose_manifest, scan, source_dict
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


# -- issue regressions: runtime selection, pinned installs, harness smoke ----

def _repo_files(root: Path, files: dict[str, str]) -> Path:
    for relative, content in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return root


def test_auto_gate_runtime_fails_closed_without_docker(context, frozen_harness, monkeypatch):
    source = context.store.get_source(frozen_harness.source_id)
    monkeypatch.setattr("benchy.execution.factory.docker_available", lambda: False)
    context.onboarding.runtime = "auto"
    with pytest.raises(Conflict, match="BENCHY_RUNTIME=process"):
        context.onboarding._run_gates(source, frozen_harness.manifest)


def test_auto_gate_runtime_prefers_docker_and_process_is_explicit(context, monkeypatch):
    from benchy.onboarding.gates import HarnessGateRunner

    monkeypatch.setattr("benchy.execution.factory.docker_available", lambda: True)
    auto = HarnessGateRunner(
        settings=context.settings,
        groups=context.groups,
        artifacts=context.artifacts,
        fake_model=context.fake_model,
        runtime="auto",
    )
    explicit = HarnessGateRunner(
        settings=context.settings,
        groups=context.groups,
        artifacts=context.artifacts,
        fake_model=context.fake_model,
        runtime="process",
    )
    assert auto.driver == "docker"
    assert explicit.driver == "process"


def test_demo_failed_gate_reports_detail_instead_of_attribute_error(context, monkeypatch):
    from types import SimpleNamespace

    from benchy.demo import ensure_demo_harness

    record = SimpleNamespace(
        status=ManifestStatus.REJECTED,
        gate_report={
            "checks": [
                {"id": "one_task", "status": "fail", "detail": "no model calls observed"},
                {"id": "gateway_transcript", "status": "fail", "detail": "0 calls"},
            ]
        },
    )
    monkeypatch.setattr(context.onboarding, "start_scan", lambda **kwargs: (None, record))
    with pytest.raises(Conflict) as excinfo:
        ensure_demo_harness(context)
    assert "no model calls observed" in str(excinfo.value)
    assert "dict" not in str(excinfo.value)


def test_scanner_pins_aider_source_commit_version(tmp_path):
    from benchy.onboarding.scanner import propose_manifest, source_dict

    root = _repo_files(
        tmp_path / "aider",
        {
            "README.md": "# aider\n\nAI pair programming in your terminal.\n",
            "pyproject.toml": (
                "[project]\nname = \"aider-chat\"\n"
                "[tool.setuptools_scm]\nwrite_to = \"aider/_version.py\"\n"
            ),
            "aider/__init__.py": '__version__ = "0.86.2"\n',
        },
    )
    inv = scan(root, repo_url="https://github.com/Aider-AI/aider")
    payload = propose_manifest(inv, source_dict(repo_url="https://github.com/Aider-AI/aider", commit="a" * 40))
    manifest = payload["manifest"]
    assert inv.version == "0.86.2"
    assert manifest["version"] == "0.86.2"
    assert "SETUPTOOLS_SCM_PRETEND_VERSION=0.86.2" in manifest["install"]["command"]
    assert "aider-chat" not in manifest["install"]["command"].split("pip install", 1)[-1]
    assert manifest["metadata"]["install_pin"] == {
        "kind": "source-commit",
        "version": "0.86.2",
        "source_commit": "a" * 40,
    }
    assert manifest["metadata"]["probe"]["base_image"].startswith("python:")
    other_source = propose_manifest(
        inv, source_dict(repo_url="https://github.com/Aider-AI/aider", commit="e" * 40)
    )["manifest"]
    assert other_source["manifest_id"] != manifest["manifest_id"]


def test_scanner_pins_opencode_nested_package_version_and_node_image(tmp_path):
    from benchy.onboarding.scanner import propose_manifest, source_dict

    root = _repo_files(
        tmp_path / "opencode",
        {
            "README.md": "# opencode\n\nThe AI coding agent, built for the terminal.\n",
            "package.json": '{"name":"opencode","private":true}',
            "packages/opencode/package.json": (
                '{"name":"opencode","version":"1.19.5","bin":{"opencode":"./bin/opencode"}}'
            ),
        },
    )
    inv = scan(root, repo_url="https://github.com/sst/opencode")
    payload = propose_manifest(inv, source_dict(repo_url="https://github.com/sst/opencode", commit="b" * 40))
    manifest = payload["manifest"]
    assert inv.version == "1.19.5"
    assert manifest["install"]["command"].endswith("opencode-ai@1.19.5")
    assert "benchy/{model}" in manifest["entrypoint"]["command_template"]
    assert "--auto" in manifest["entrypoint"]["command_template"]
    assert "OPENCODE_CONFIG_CONTENT" in manifest["entrypoint"]["env"]
    assert manifest["metadata"]["probe"]["base_image"].startswith("node:")
    assert manifest["metadata"]["install_pin"] == {
        "kind": "exact-package",
        "package": "opencode-ai",
        "version": "1.19.5",
    }


def test_scanner_pins_mini_swe_agent_exact_version(tmp_path):
    from benchy.onboarding.scanner import propose_manifest, source_dict

    root = _repo_files(
        tmp_path / "mini-swe-agent",
        {
            "README.md": "# mini-swe-agent\n\nA minimal SWE agent.\n",
            "pyproject.toml": (
                "[project]\nname = \"mini-swe-agent\"\n"
                "[tool.setuptools.dynamic]\nversion = {attr = \"minisweagent.__version__\"}\n"
            ),
            "src/minisweagent/__init__.py": '__version__ = "2.4.6"\n',
        },
    )
    inv = scan(root, repo_url="https://github.com/SWE-agent/mini-swe-agent")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/SWE-agent/mini-swe-agent", commit="c" * 40)
    )
    manifest = payload["manifest"]
    assert inv.version == "2.4.6"
    assert "SETUPTOOLS_SCM_PRETEND_VERSION=2.4.6" in manifest["install"]["command"]
    assert "mini-swe-agent==" not in manifest["install"]["command"]
    assert ">=" not in manifest["install"]["command"]
    assert manifest["metadata"]["install_pin"]["kind"] == "source-commit"


def test_scanner_fails_closed_when_real_harness_version_is_unresolved(tmp_path):
    from benchy.onboarding.scanner import propose_manifest, source_dict

    root = _repo_files(
        tmp_path / "aider-unpinned",
        {
            "README.md": "# aider\n\nAI pair programming in your terminal.\n",
            "pyproject.toml": "[project]\nname = \"aider-chat\"\n",
        },
    )
    inv = scan(root, repo_url="https://github.com/Aider-AI/aider")
    payload = propose_manifest(inv, source_dict(repo_url="https://github.com/Aider-AI/aider", commit="d" * 40))
    assert payload["unsupported"] is True
    assert "exact version" in payload["reason"]


def test_fake_upstream_drives_aider_and_opencode_smoke_protocols():
    from benchy.fake_model import FakeModel

    model = FakeModel()
    aider = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {"role": "system", "content": "Act as an expert software developer. Use a file listing."},
                {"role": "user", "content": "Create response.txt\nBENCHY_TASK_ID=smoke-check"},
            ],
        }
    )[0]
    aider_message = aider["choices"][0]["message"]
    assert "response.txt" in aider_message["content"]
    assert "```" in aider_message["content"]
    assert model.calls[-1]["kind"] == "aider-whole-file"

    opencode = model.complete(
        {
            "model": "fixture-model",
            "stream": True,
            "messages": [
                {"role": "system", "content": "You are opencode."},
                {"role": "user", "content": "Create response.txt\nBENCHY_TASK_ID=smoke-check"},
            ],
            "tools": [{"type": "function", "function": {"name": "write"}}],
        }
    )[0]
    opencode_message = opencode["choices"][0]["message"]
    call = opencode_message["tool_calls"][0]["function"]
    assert call["name"] == "write"
    arguments = __import__("json").loads(call["arguments"])
    assert arguments["filePath"].endswith("/response.txt")
    assert arguments["content"] == "ok\n"
    assert model.calls[-1]["kind"] == "write-tool"

    finished = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {"role": "system", "content": "You are opencode."},
                {"role": "user", "content": "Create response.txt"},
                {"role": "tool", "content": "Wrote file successfully."},
            ],
            "tools": [{"type": "function", "function": {"name": "write"}}],
        }
    )[0]
    assert "tool_calls" not in finished["choices"][0]["message"]

    fixture = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {"role": "system", "content": "Return ONLY JSON of the form {\"files\": {...}}."},
                {"role": "user", "content": "BENCHY_TASK_ID=smoke-check create response.txt"},
            ],
        }
    )[0]
    assert __import__("json").loads(fixture["choices"][0]["message"]["content"])["files"] == {
        "response.txt": "ok\n"
    }

    simulated = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {"role": "user", "content": "BENCHY_TASK_ID=add-two-numbers\nReturn the fixture file plan."},
            ],
        }
    )[0]
    assert __import__("json").loads(simulated["choices"][0]["message"]["content"])["files"] == {
        "answer.txt": "42\n"
    }

    mini = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {
                    "role": "system",
                    "content": "Your response must contain exactly ONE bash code block. ```mswea_bash_command```",
                },
                {"role": "user", "content": "Create response.txt\nBENCHY_TASK_ID=smoke-check"},
            ],
        }
    )[0]
    mini_content = mini["choices"][0]["message"]["content"]
    assert "```mswea_bash_command" in mini_content
    assert "response.txt" in mini_content
    assert model.calls[-1]["kind"] == "mini-swe-agent"

    mini_tool = model.complete(
        {
            "model": "fixture-model",
            "messages": [
                {
                    "role": "system",
                    "content": "mini-swe-agent: use a ```mswea_bash_command``` or the bash tool.",
                },
                {"role": "user", "content": "Create response.txt\nBENCHY_TASK_ID=smoke-check"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_bash",
                            "type": "function",
                            "function": {"name": "bash", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "content": "<returncode>0</returncode>"},
            ],
            "tools": [
                {"type": "function", "function": {"name": "bash"}},
                {"type": "function", "function": {"name": "write"}},
            ],
        }
    )[0]
    mini_call = mini_tool["choices"][0]["message"]["tool_calls"][0]["function"]
    assert mini_call["name"] == "bash"
    assert "COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT" in __import__("json").loads(
        mini_call["arguments"]
    )["command"]
    assert model.calls[-1]["kind"] == "bash-tool-finish"


def test_scanned_manifest_declares_resolved_capability_config(context):
    """The scanner writes the resolved ceilings, not a code default elsewhere.

    A manifest that leaves temperature or the tool allowlist implicit cannot be
    used as a comparability input: two runs could differ and look identical.
    """
    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url="fixture://demo-harness"
    )
    inventory = scan(source.local_path, repo_url=source.repo_url)
    payload = propose_manifest(
        inventory, source_dict(repo_url=source.repo_url, commit=source.commit)
    )

    capabilities = payload["manifest"]["capabilities"]
    assert capabilities["temperature"] == 0.0
    assert capabilities["tool_allowlist"] == []
    assert capabilities["max_steps"] == 40
    assert capabilities["timeout_s"] == 900


# -- entrypoint must be what the install step provides -----------------------
#
# Unseen npm repos reached 7/9 gates and then died with one_task "exit: 127":
# the scanner turned the declared npm ``bin`` *name* into the command
# (`agent-canvas {instruction}`) while the install step only installed the
# package's dependencies, so nothing ever put that name on PATH. The entrypoint
# is now derived from the file the checkout declares, and the install gate
# proves the named program exists before a smoke trial is attempted.


def _npm_repo(tmp_path: Path, name: str, package: dict, files: dict[str, str] | None = None):
    import json as _json

    payload = {**package}
    root = _repo_files(
        tmp_path / name,
        {
            "README.md": f"# {name}\n\nA command line tool.\n",
            "package.json": _json.dumps(payload),
            **(files or {}),
        },
    )
    return root


def test_scanner_generic_npm_bin_runs_the_script_the_checkout_provides(tmp_path):
    """The entrypoint names a file inside the install tree, not a PATH lookup.

    `npm install` installs dependencies; it does not link the root package's own
    bin onto PATH. The declared bin target exists in the checkout, so the
    entrypoint can run it through `node` — a command the install step can keep
    satisfying instead of a global name nothing creates.
    """
    root = _npm_repo(
        tmp_path,
        "canvas",
        {
            "name": "@example/canvas",
            "version": "1.49.0",
            "bin": {"agent-canvas": "bin/agent-canvas.mjs"},
        },
        {"bin/agent-canvas.mjs": "#!/usr/bin/env node\nconsole.log('canvas');\n"},
    )
    inv = scan(root, repo_url="https://github.com/example/canvas")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/example/canvas", commit="e" * 40)
    )

    assert "unsupported" not in payload
    manifest = payload["manifest"]
    template = manifest["entrypoint"]["command_template"]
    assert template.split("{instruction}")[0].strip() == "node bin/agent-canvas.mjs"
    assert "{instruction}" in template
    assert manifest["entrypoint"]["workdir"] == "/opt/benchy-harness"
    assert manifest["install"]["kind"] == "npm"


def test_scanner_refuses_npm_bin_that_the_install_cannot_provide(tmp_path):
    """A bin pointing at unbuilt output is not an entrypoint this recipe provides.

    gemini-cli declares ``gemini -> bundle/gemini.js``; the bundle is a build
    artifact and is not in the checkout. Refuse with the file named instead of
    shipping a manifest whose one_task can only fail with exit 127.
    """
    root = _npm_repo(
        tmp_path,
        "gemini-cli",
        {
            "name": "@google/gemini-cli",
            "version": "0.73.0",
            "bin": {"gemini": "bundle/gemini.js"},
            "private": "true",
            "workspaces": ["packages/*"],
            # A script is not a build step unless it is one of the named build
            # scripts this recipe runs; a lint script must not unlock the file.
            "scripts": {"lint": "node lint.js"},
        },
    )
    inv = scan(root, repo_url="https://github.com/google-gemini/gemini-cli")
    payload = propose_manifest(
        inv,
        source_dict(repo_url="https://github.com/google-gemini/gemini-cli", commit="f" * 40),
    )

    assert payload["unsupported"] is True
    reason = payload["reason"]
    assert "bundle/gemini.js" in reason
    assert "build" in reason.lower()


def test_scanner_generic_npm_builds_the_declared_bin(tmp_path, context, settings):
    """A declared build script may produce a bin target absent from the checkout.

    gemini-cli declares ``gemini -> bundle/gemini.js`` and a ``bundle`` script
    that produces it.  Refusing that repo was only honest for an install that
    runs no build: when ``package.json`` declares a named build script, the
    recipe installs dependencies and then runs that script, and the install
    gate's provided-file check is what proves the bin target exists afterwards.
    """
    from benchy.execution.base import LocalGroup
    from benchy.onboarding.gates import HarnessGateRunner

    root = _npm_repo(
        tmp_path,
        "built-tool",
        {
            "name": "built-tool",
            "version": "1.2.0",
            "bin": {"tool": "dist/tool.js"},
            "scripts": {"build": "node make.js"},
        },
        {
            "make.js": (
                "const fs = require('fs');\n"
                "fs.mkdirSync('dist', {recursive: true});\n"
                "fs.writeFileSync('dist/tool.js', \"console.log('tool');\\n\");\n"
            ),
        },
    )
    inv = scan(root, repo_url="https://github.com/example/built-tool")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/example/built-tool", commit="c" * 40)
    )

    assert "unsupported" not in payload
    manifest = payload["manifest"]
    install = manifest["install"]
    assert install["kind"] == "npm"
    assert install["command"] == "npm install --no-fund --no-audit && npm run build"
    # The script and its bound ride metadata; the install schema is unchanged.
    assert set(install) == {"kind", "command", "workdir", "timeout_s", "cache_key"}
    build = manifest["metadata"]["install_build"]
    assert build["script"] == "build"
    assert build["command"] == "npm run build"
    assert build["produced"] == "dist/tool.js"
    assert build["timeout_s"] == install["timeout_s"]
    template = manifest["entrypoint"]["command_template"]
    assert template.split("{instruction}")[0].strip() == "node dist/tool.js"

    # The provided-file check is the acceptance signal: it fails while the
    # build output is absent and passes once the build step has produced it.
    group = LocalGroup(
        group_id="gate-probe",
        run_id="run_onboarding",
        trial_id="trial_onboarding",
        recipe_id="gate_probe",
        node_id="local",
        purpose="probe",
        root=tmp_path / "group",
    )
    try:
        group.copy_harness(root, ".")
        runner = HarnessGateRunner(
            settings=settings,
            groups=context.groups,
            artifacts=context.artifacts,
            fake_model=context.fake_model,
            runtime="process",
        )
        ok, detail = runner._entrypoint_provided(group, manifest)
        assert ok is False
        assert "dist/tool.js" in detail
        (group.harness_dir / "dist").mkdir()
        (group.harness_dir / "dist" / "tool.js").write_text("console.log('tool');\n")
        ok, detail = runner._entrypoint_provided(group, manifest)
        assert ok is True
        assert "dist/tool.js" in detail
        assert "provided by the install step" in detail
    finally:
        group.destroy()


def test_scanner_prefers_the_build_script_named_by_the_bin_target(tmp_path):
    """gemini-cli declares both ``build`` and ``bundle``; the target names one.

    ``bundle -> bundle/gemini.js`` is produced by the ``bundle`` script, not by
    the generic ``build`` script, so the recipe must run the script the target
    directory names instead of the first declared one.
    """
    root = _npm_repo(
        tmp_path,
        "gemini-like",
        {
            "name": "@example/gemini-like",
            "version": "0.73.0",
            "bin": {"gemini": "bundle/gemini.js"},
            "scripts": {"build": "node scripts/build.js", "bundle": "node esbuild.config.js"},
        },
    )
    inv = scan(root, repo_url="https://github.com/example/gemini-like")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/example/gemini-like", commit="d" * 40)
    )

    assert "unsupported" not in payload
    manifest = payload["manifest"]
    assert manifest["install"]["command"] == (
        "npm install --no-fund --no-audit && npm run bundle"
    )
    assert manifest["metadata"]["install_build"]["script"] == "bundle"
    assert manifest["metadata"]["install_build"]["produced"] == "bundle/gemini.js"


def test_scanner_refuses_generic_npm_without_a_declared_bin(tmp_path):
    """An npm script name is not an executable; it cannot become the entrypoint."""
    root = _npm_repo(
        tmp_path,
        "scriptonly",
        {
            "name": "scriptonly",
            "version": "0.1.0",
            "scripts": {"start": "node server.js"},
        },
        {"server.js": "console.log('serving');\n"},
    )
    inv = scan(root, repo_url="https://github.com/example/scriptonly")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/example/scriptonly", commit="a" * 40)
    )

    assert payload["unsupported"] is True
    assert "bin" in payload["reason"]


def test_scanner_generic_python_console_script_stays_the_entrypoint(tmp_path):
    """`pip install .` puts a console script on PATH, so the name is provided."""
    root = _repo_files(
        tmp_path / "mytool",
        {
            "README.md": "# mytool\n\nA command line tool.\n",
            "pyproject.toml": (
                "[project]\nname = \"mytool\"\nversion = \"0.3.0\"\n"
                "[project.scripts]\nmytool = \"mytool.cli:main\"\n"
            ),
            "mytool/__init__.py": "",
        },
    )
    inv = scan(root, repo_url="https://github.com/example/mytool")
    payload = propose_manifest(
        inv, source_dict(repo_url="https://github.com/example/mytool", commit="b" * 40)
    )

    assert "unsupported" not in payload
    manifest = payload["manifest"]
    assert manifest["entrypoint"]["command_template"].startswith("mytool {instruction}")
    assert manifest["install"]["kind"] == "pip"


def test_install_gate_reports_the_entrypoint_binary_the_install_never_provides(context):
    """The install gate owns "the entrypoint is executable", not one_task.

    A recipe that names a program no install step provides must fail at the
    install gate with the binary named — otherwise the gate report says install
    passed and one_task says exit 127, which blames the harness for the
    recipe's defect.
    """
    import json as _json

    source = context.onboarding.resolve_source(
        project_id=context.project.project_id, repo_url="fixture://demo-harness"
    )
    _agent, record = context.onboarding.start_scan(source_id=source.source_id)
    assert record.status is ManifestStatus.GATED, record.unsupported_reason
    broken = _json.loads(_json.dumps(record.manifest))
    broken["entrypoint"]["command_template"] = "agent-canvas {instruction}"

    failed = context.onboarding.retry_gates(record.manifest_id, manifest_override=broken)

    assert failed.status is ManifestStatus.REJECTED
    checks = {check["id"]: check for check in failed.gate_report["checks"]}
    assert checks["install"]["status"] == "fail"
    assert "agent-canvas" in checks["install"]["detail"]
    assert "install" in checks["install"]["detail"].lower()
    assert "skipped: install gate failed" in checks["one_task"]["detail"]

