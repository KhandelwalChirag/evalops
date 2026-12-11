"""The assistant overlay channel (E2-writer).

Contract: ``ops/specs/E2-additive-authority.md`` §1.1-§1.3 and §3.1 — a bounded
``overlay`` array on the setup-assistant response is applied by the agent through
``fs.write`` *before* the manifest is normalized, so the runtime-derived digest
lands in the same round as the gate run. Attempt 0 stays manifest-only, the
channel is shape-checked and bounded, a repeated file never burns a second write,
and the step trace quotes only the parsed proposal: no overlay/write-payload byte
and no raw reply text reaches it, because the ``*.propose`` excerpt is derived
from ``parsed`` and never sliced from the reply.
"""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from benchy.artifacts import ArtifactStore
from benchy.domain import GateCheck
from benchy.hashing import hash_tree, sha256_text
from benchy.onboarding.agent import (
    MAX_REPAIR_ITERATIONS,
    AgentBudgets,
    AgentSpec,
    OnboardingAgent,
)
from benchy.onboarding.assistant import (
    AssistantLimits,
    AssistantRequest,
    AssistantResponse,
    SetupAssistant,
    parse_setup_payload,
)
from benchy.onboarding.gates import GateOutcome
from benchy.onboarding.overlay import overlay_files
from benchy.onboarding.scanner import propose_manifest, scan, source_dict
from benchy.states import AgentRunStatus


class _Reply(SetupAssistant):
    """A scripted assistant: one reply per round, requests recorded in order."""

    kind = "fake"

    def __init__(self, replies):
        super().__init__(model="fake-model", limits=AssistantLimits())
        self.replies = list(replies)
        self.requests: list[AssistantRequest] = []

    def _invoke(self, request: AssistantRequest):  # pragma: no cover - overridden
        raise AssertionError("_Reply overrides propose")

    def propose(self, request: AssistantRequest) -> AssistantResponse:
        self.requests.append(request)
        if not self.replies:
            return AssistantResponse(status="error", error="fake assistant has no reply")
        payload = self.replies.pop(0)
        return AssistantResponse(
            status="ok", text=json.dumps(payload, sort_keys=True), parsed=payload,
            prompt_tokens=1, completion_tokens=1,
        )


def _repo(tmp_path: Path):
    root = tmp_path / "aider"
    (root / "aider").mkdir(parents=True)
    (root / "README.md").write_text("# aider\n\nAI pair programming. Use --yes for headless runs.\n")
    (root / "pyproject.toml").write_text('[project]\nname = "aider-chat"\nversion = "0.86.2"\n')
    (root / "aider" / "__init__.py").write_text('__version__ = "0.86.2"\n')
    inventory = scan(root, repo_url="https://github.com/Aider-AI/aider")
    source = source_dict(repo_url="https://github.com/Aider-AI/aider", commit="a" * 40, license="Apache-2.0")
    baseline = propose_manifest(inventory, source)
    assert baseline["manifest"]["version"] == "0.86.2"
    return inventory, source, baseline


def _agent(inventory, source, replies, probe_root: Path, *, gate_runner=None, artifacts=None):
    fake = _Reply(replies)
    spec = AgentSpec(budgets=AgentBudgets(max_steps=400, max_tool_calls=400))
    agent = OnboardingAgent(
        inventory=inventory, source=source, spec=spec, assistant=fake,
        assistant_info=fake.describe(), probe_root=probe_root,
        gate_runner=gate_runner, artifacts=artifacts,
    )
    return agent, fake, probe_root / "overlay"


class _UnparsableReply(SetupAssistant):
    """A reply the setup parser cannot read: raw text, empty ``parsed``.

    This is the shape a real adapter reports when ``parse_setup_payload``
    returns ``None`` — a model that answered in prose, in a fenced block with a
    syntax slip, or in a nearly-JSON envelope. ``AssistantResponse.parsed``
    stays ``{}``, so there is no key for a shape mask to hang on.
    """

    kind = "fake-unparsable"

    def __init__(self, text: str):
        super().__init__(model="fake-model", limits=AssistantLimits())
        self.text = text
        self.requests: list[AssistantRequest] = []

    def _invoke(self, request: AssistantRequest):  # pragma: no cover - overridden
        raise AssertionError("_UnparsableReply overrides propose")

    def propose(self, request: AssistantRequest) -> AssistantResponse:
        self.requests.append(request)
        return AssistantResponse(
            status="invalid_output", text=self.text, parsed={}, error="no JSON",
            prompt_tokens=1, completion_tokens=1,
        )


class _ProseReply(SetupAssistant):
    """A reply that parses, but not before wrapping the object in prose.

    ``parse_setup_payload`` scans for the first ``{`` and decodes from there, so
    a setup object embedded in commentary still parses: ``parsed`` is the
    extracted object while ``text`` is that object plus the model's prose around
    it. This is the shape where a shape-keyed mask has no key to key on and the
    reply is nevertheless not the parsed object.
    """

    kind = "fake-prose"

    def __init__(self, text: str, parsed: dict):
        super().__init__(model="fake-model", limits=AssistantLimits())
        self.text = text
        self.parsed = dict(parsed)
        self.requests: list[AssistantRequest] = []

    def _invoke(self, request: AssistantRequest):  # pragma: no cover - overridden
        raise AssertionError("_ProseReply overrides propose")

    def propose(self, request: AssistantRequest) -> AssistantResponse:
        self.requests.append(request)
        return AssistantResponse(
            status="ok", text=self.text, parsed=dict(self.parsed),
            prompt_tokens=1, completion_tokens=1,
        )


def _gate_outcome(
    passed: bool, *, fail_gate: str = "install", detail: str = "ModuleNotFoundError: No module named 'x'"
) -> GateOutcome:
    checks = [
        GateCheck(
            gate_id=fail_gate, required=True, status="pass" if passed else "fail",
            detail="install command completed" if passed else detail, evidence="gate-evidence",
        ),
        GateCheck(gate_id="one_task", required=True, status="pass", detail="smoke ok"),
    ]
    return GateOutcome(checks=checks, verdict="pass" if passed else "fail")


def _fails_then_passes():
    calls: list[dict] = []

    def gate_runner(manifest):
        calls.append(manifest)
        return _gate_outcome(len(calls) > 1)

    return gate_runner, calls


def _written(root: Path) -> list[str]:
    return sorted(item.relative_to(root).as_posix() for item in overlay_files(root))


def _steps(outcome) -> str:
    return json.dumps([step.to_dict() for step in outcome.steps], sort_keys=True, default=str)


def _decision(outcome, name: str) -> list:
    return [step for step in outcome.steps if step.kind == "decision" and step.name == name]


def test_assistant_overlay_channel_writes_through_fs_write_and_binds_digest(tmp_path, settings):
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    base_image = manifest["metadata"]["probe"]["base_image"]
    dockerfile = f"FROM {base_image}\nRUN pip install x==1\n"
    shim = "#!/bin/sh\nexit 0\n"
    gate_runner, gate_calls = _fails_then_passes()
    store = ArtifactStore(settings)
    replies = [
        {"manifest": deepcopy(manifest)},
        {
            "manifest": deepcopy(manifest),
            "overlay": [
                {"path": "Dockerfile", "content": dockerfile},
                {"path": "runtime/shim.sh", "content": shim},
            ],
        },
    ]
    agent, fake, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe",
        gate_runner=gate_runner, artifacts=store,
    )
    outcome = agent.run()

    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    assert len(gate_calls) == 2
    # The bytes reach the overlay through the fs.write tool, not a hidden channel.
    writes = [step for step in outcome.steps if step.kind == "tool" and step.name == "fs.write"]
    assert len(writes) == 2
    assert _written(overlay_root) == ["Dockerfile", "runtime/shim.sh"]

    result_manifest = outcome.proposal.payload["manifest"]
    block = result_manifest["metadata"]["overlay"]
    # The digest is the runtime's hash of the written tree, not anything declared.
    assert block["digest"] == hash_tree(overlay_root) != ""
    assert block["base_image"] == base_image
    assert block["file_count"] == 2
    # It is bound before the gate run of the same round.
    assert gate_calls[1]["metadata"]["overlay"]["digest"] == hash_tree(overlay_root)
    assert "overlay" not in manifest["metadata"]
    assert store.has(block["artifact_sha256"])
    assert len(fake.requests) == 2


def test_assistant_overlay_channel_refuses_a_bad_path_and_feeds_it_back(tmp_path):
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    base_image = manifest["metadata"]["probe"]["base_image"]
    gate_runner, gate_calls = _fails_then_passes()
    replies = [
        {"manifest": deepcopy(manifest)},
        {
            "manifest": deepcopy(manifest),
            "overlay": [
                {"path": "../escape", "content": "x"},
                {"path": "Dockerfile", "content": "FROM ubuntu:22.04\nRUN pip install x==1\n"},
            ],
        },
        {
            "manifest": deepcopy(manifest),
            "overlay": [{"path": "Dockerfile", "content": f"FROM {base_image}\nRUN pip install x==1\n"}],
        },
    ]
    agent, fake, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    # Round 1 refused every file, so that round never re-ran the gates.
    assert len(gate_calls) == 2
    retry_prompt = fake.requests[2].prompt
    assert "overlay.absolute" in retry_prompt
    assert "overlay.base_image_mismatch" in retry_prompt
    assert _written(overlay_root) == ["Dockerfile"]
    assert outcome.proposal.payload["manifest"]["metadata"]["overlay"]["digest"] == hash_tree(overlay_root)


def test_assistant_overlay_channel_is_manifest_only_on_attempt_zero(tmp_path):
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    base_image = manifest["metadata"]["probe"]["base_image"]
    content = f"FROM {base_image}\nRUN pip install x==1\n"
    gate_calls: list[dict] = []

    def gate_runner(candidate):
        gate_calls.append(candidate)
        return _gate_outcome(True)

    replies = [{"manifest": deepcopy(manifest), "overlay": [{"path": "Dockerfile", "content": content}]}]
    agent, fake, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    assert _written(overlay_root) == []
    assert not overlay_root.exists() or overlay_files(overlay_root) == []
    assert len(gate_calls) == 1  # the manifest was still evaluated
    assert "overlay" not in outcome.proposal.payload["manifest"]["metadata"]
    ignored = _decision(outcome, "overlay.ignored")
    assert len(ignored) == 1
    recorded = ignored[0].output
    assert recorded["files"] == [{"path": "Dockerfile", "sha256": sha256_text(content)}]
    assert content not in json.dumps(recorded)


def test_assistant_overlay_channel_is_bounded_and_deduplicated(tmp_path):
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    base_image = manifest["metadata"]["probe"]["base_image"]
    legal = f"FROM {base_image}\nRUN pip install x==1\n"

    # Bound 1 and bound 2: the response is refused whole, so nothing is written.
    gate_runner, gate_calls = _fails_then_passes()
    too_many = [{"path": f"runtime/f{index}.sh", "content": "x"} for index in range(9)]
    oversized = [{"path": "runtime/big.sh", "content": "x" * (12 * 1024 + 1)}]
    replies = [
        {"manifest": deepcopy(manifest)},
        {"manifest": deepcopy(manifest), "overlay": too_many},
        {"manifest": deepcopy(manifest), "overlay": oversized},
    ]
    agent, fake, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    assert _written(overlay_root) == []
    assert agent.tools.overlay_writes == 0
    assert len(gate_calls) == 1  # only the manifest-only round ran the gates
    assert "at most 8 files" in fake.requests[2].prompt
    fallback = _decision(outcome, "assistant.fallback")
    assert fallback and "12288" in fallback[0].output["reason"]

    # Dedupe: the same file re-sent on the next repair round is one write, and the
    # second round does not trip the repeated-identical-tool-call stop.
    gate_calls = []

    def failing_twice(candidate):
        gate_calls.append(candidate)
        return _gate_outcome(len(gate_calls) > 2)

    replies = [
        {"manifest": deepcopy(manifest)},
        {"manifest": deepcopy(manifest), "overlay": [{"path": "Dockerfile", "content": legal}]},
        {"manifest": deepcopy(manifest), "overlay": [{"path": "Dockerfile", "content": legal}]},
    ]
    agent2, _, overlay_root2 = _agent(
        inventory, source, replies, tmp_path / "probe-dedupe", gate_runner=failing_twice
    )
    outcome2 = agent2.run()

    assert outcome2.status is AgentRunStatus.SUCCEEDED, outcome2.error
    assert agent2.tools.overlay_writes == 1
    assert len([step for step in outcome2.steps if step.name == "fs.write"]) == 1
    assert _written(overlay_root2) == ["Dockerfile"]
    assert len(gate_calls) == 3
    assert not [step for step in outcome2.steps if step.status == "error" and step.name == "fs.write"]


def test_assistant_overlay_content_never_enters_the_step_trace(tmp_path):
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    base_image = manifest["metadata"]["probe"]["base_image"]
    secret_shaped = "uniquely-authored-overlay-bytes-4f1c"
    content = f"FROM {base_image}\nRUN pip install {secret_shaped}==0.1\n"
    gate_runner, _ = _fails_then_passes()
    replies = [
        {"manifest": deepcopy(manifest)},
        {"manifest": deepcopy(manifest), "overlay": [{"path": "Dockerfile", "content": content}]},
    ]
    agent, _, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    assert _written(overlay_root) == ["Dockerfile"]
    trace = _steps(outcome)
    assert secret_shaped not in trace
    assert content not in trace
    assert sha256_text(content) in trace


def test_assistant_overlay_refusal_never_puts_authored_bytes_in_the_trace(tmp_path):
    """A refusal is the arm where authored bytes come back to us in a message.

    Rule 10 names the first instruction it read, so the refused ``FROM`` line is
    in the exception text. It may reach the next prompt (the assistant has to see
    why it was refused) but it may not reach ``agent_run.steps``, the trace or
    the report.
    """
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    marker = "uniquely-authored-overlay-bytes-9c2e"
    refused = {
        "manifest": deepcopy(manifest),
        "overlay": [
            {"path": "Dockerfile", "content": f"FROM {marker}-image\nRUN pip install x==1\n"}
        ],
    }
    replies = [{"manifest": deepcopy(manifest)}] + [deepcopy(refused) for _ in range(MAX_REPAIR_ITERATIONS)]
    gate_runner, gate_calls = _fails_then_passes()
    agent, fake, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    # The refusal is real and kept the loop honest: nothing was written, the
    # overlay round never re-ran the gates, and the run fell back to the
    # deterministic path rather than guessing a manifest.
    assert _written(overlay_root) == []
    assert len(gate_calls) == 1
    assert outcome.report["comparison"]["fallback_used"] is True
    assert "overlay channel refused" in outcome.report["assistant"]["fallback"]

    trace = _steps(outcome)
    report = json.dumps(outcome.report, sort_keys=True, default=str)
    assert marker not in trace
    assert marker not in report
    # The refusal is still evidence: its code and the digest of the refused bytes.
    assert "overlay.base_image_mismatch" in trace
    assert sha256_text(f"FROM {marker}-image\nRUN pip install x==1\n") in trace
    # ... and the assistant still sees the detail, or it cannot repair the round.
    assert marker in fake.requests[-1].prompt


def test_assistant_overlay_excerpt_masks_a_non_list_overlay(tmp_path):
    """The excerpt mask keys on the ``overlay`` key, not on the accepted shape.

    Sending one object where the channel wants a one-element array is an
    ordinary model shape error, and it is refused before anything is written.
    The reply that carries it is still assistant-authored text, so the
    ``*.propose`` step must no more quote it than it quotes a legal array.
    """
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    marker = "uniquely-authored-overlay-bytes-7b41"
    refused = {
        "manifest": deepcopy(manifest),
        "overlay": {"path": "Dockerfile", "content": f"FROM {marker}-image\nRUN pip install x==1\n"},
    }
    replies = [{"manifest": deepcopy(manifest)}] + [
        deepcopy(refused) for _ in range(MAX_REPAIR_ITERATIONS)
    ]
    gate_runner, gate_calls = _fails_then_passes()
    agent, _, overlay_root = _agent(
        inventory, source, replies, tmp_path / "probe", gate_runner=gate_runner
    )
    outcome = agent.run()

    # The shape error is a refusal, not a write: the gates ran once and the run
    # fell back to the deterministic manifest instead of guessing.
    assert _written(overlay_root) == []
    assert len(gate_calls) == 1
    assert outcome.report["comparison"]["fallback_used"] is True
    assert "overlay channel refused" in outcome.report["assistant"]["fallback"]
    assert "overlay must be a list" in outcome.report["assistant"]["fallback"]

    trace = _steps(outcome)
    report = json.dumps(outcome.report, sort_keys=True, default=str)
    assert marker not in trace
    assert marker not in report
    # The shape refusal is still evidence, and it names no authored byte.
    assert "overlay must be a list of {path, content} objects" in trace


def test_invalid_reply_excerpt_carries_no_authored_bytes(tmp_path):
    """An unparsable reply has no ``overlay`` key, and it is still authored text.

    ``parse_setup_payload`` returns ``None`` for a reply whose JSON is fenced
    with a syntax slip, so ``AssistantResponse.parsed`` is ``{}`` and the
    shape-keyed mask has nothing to mask. The raw reply is nevertheless the same
    class of object the mask exists for — the model chose every byte of it —
    and up to 4000 characters of it used to land in ``*.propose``. The step
    keeps the digest and the length; the text stays out of the trace and the
    report, and the run still falls back cleanly instead of crashing.
    """
    inventory, source, baseline = _repo(tmp_path)
    marker = "uniquely-authored-invalid-reply-bytes-31fa"
    text = (
        "Sure, here is the harness setup:\n\n"
        "```json\n"
        '{"manifest": {"name": "x"},\n'
        ' "overlay": [\n'
        f'  {{"path": "Dockerfile", "content": "FROM {marker}-image\\nRUN pip install x==1\\n"}},\n'
        " ]}\n"
        "```\n"
        "That trailing comma is harmless, right?\n"
    )
    # The reply really is unparsable; otherwise this test would exercise the
    # overlay arm that is already masked and prove nothing about this one.
    assert parse_setup_payload(text) is None

    fake = _UnparsableReply(text)
    spec = AgentSpec(budgets=AgentBudgets(max_steps=400, max_tool_calls=400))
    gate_runner, gate_calls = _fails_then_passes()
    agent = OnboardingAgent(
        inventory=inventory, source=source, spec=spec, assistant=fake,
        assistant_info=fake.describe(), probe_root=tmp_path / "probe",
        gate_runner=gate_runner,
    )
    outcome = agent.run()

    # An unparsable reply is a fallback, not a crash, and it never reaches the gates.
    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    assert outcome.report["comparison"]["fallback_used"] is True
    assert len(gate_calls) == 0

    trace = _steps(outcome)
    report = json.dumps(outcome.report, sort_keys=True, default=str)
    assert marker not in trace
    assert marker not in report
    assert text not in trace
    assert text not in report

    # The reply is still evidence: its digest and length are traced, and the
    # status that explains the fallback is traced too.
    propose = [step for step in outcome.steps if step.kind == "assistant" and step.name.endswith(".propose")]
    assert len(propose) == 1
    recorded = propose[0].output
    assert recorded["status"] == "invalid_output"
    assert recorded["response_sha"] == sha256_text(text)
    assert recorded["error"] == "no JSON"
    excerpt = recorded["response_excerpt"]
    # The excerpt is content-free by construction: two facts about the unread
    # text, and nothing else.
    assert json.loads(excerpt) == {
        "unparsed_reply_chars": len(text),
        "unparsed_reply_sha256": sha256_text(text),
    }
    assert marker not in excerpt
    # ... and the assistant is not re-prompted with its own text: the fallback
    # is terminal, so the trace is the only place this could have escaped.
    assert len(fake.requests) == 1


def test_parsed_reply_excerpt_is_derived_from_parsed_not_text(tmp_path):
    """A parsed reply is not a pure-JSON reply, and the difference is prose.

    ``parse_setup_payload`` scans for the first ``{`` and decodes from there, so
    a setup object embedded in commentary parses: ``parsed`` is the extracted
    object and the prose around it exists only in ``text``. A shape-keyed mask
    has no key to key on here, and an excerpt sliced from the reply would put
    the model's prose — which the parser never read — into ``*.propose``, hence
    into ``agent_run.steps`` and the trace artifact. The excerpt is the parsed
    proposal, and ``response_sha`` still carries the raw reply's identity, so
    nothing diagnostic is lost.
    """
    inventory, source, baseline = _repo(tmp_path)
    manifest = deepcopy(baseline["manifest"])
    marker = "uniquely-authored-prose-bytes-5e0d"
    payload = {"manifest": deepcopy(manifest)}
    text = (
        f"Here is my proposal. {marker} is my build note.\n\n"
        + json.dumps(payload, sort_keys=True)
        + "\n\nTell me if you want the overlay too.\n"
    )
    parsed = parse_setup_payload(text)
    # The reply really parses, prose and all. Without this the test would drift
    # onto the unparsable arm, which already keeps its text out of the trace.
    assert parsed is not None
    assert parsed == payload

    fake = _ProseReply(text, parsed)
    spec = AgentSpec(budgets=AgentBudgets(max_steps=400, max_tool_calls=400))
    agent = OnboardingAgent(
        inventory=inventory, source=source, spec=spec, assistant=fake,
        assistant_info=fake.describe(), probe_root=tmp_path / "probe",
        gate_runner=lambda _manifest: _gate_outcome(True),
    )
    outcome = agent.run()

    # The run still reaches its terminal state, on one request.
    assert outcome.status is AgentRunStatus.SUCCEEDED, outcome.error
    assert len(fake.requests) == 1

    trace = _steps(outcome)
    report = json.dumps(outcome.report, sort_keys=True, default=str)
    assert marker not in trace
    assert marker not in report
    assert text not in trace
    assert text not in report

    propose = [step for step in outcome.steps if step.kind == "assistant" and step.name.endswith(".propose")]
    assert len(propose) == 1
    recorded = propose[0].output
    assert recorded["status"] == "ok"
    assert recorded["response_sha"] == sha256_text(text)
    excerpt = json.loads(recorded["response_excerpt"])
    # A projection of the parsed proposal: the keys the parser read, and no
    # byte the reply carried around them.
    assert set(excerpt) <= set(parsed)
    assert excerpt == parsed
    assert marker not in recorded["response_excerpt"]

