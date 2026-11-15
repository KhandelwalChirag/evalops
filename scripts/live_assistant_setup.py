#!/usr/bin/env python3
"""Opt-in live check for the setup-assistant flow.

This is not part of the test suite and has no deterministic guarantee. It runs
the real onboarding agent, the real assistant adapter, and the real gates
against one repository, then prints an honest summary of what happened.

Example (bounded by the shell, using a dedicated CLI home)::

    BENCHY_SETUP_ASSISTANT_HOME=/tmp/benchy-opencode-home \\
    BENCHY_SETUP_ASSISTANT_VERSION=2.3.0 \\
    timeout 900 python scripts/live_assistant_setup.py \\
        --home /tmp/benchy-live --repo /tmp/repos/mini-swe-agent \\
        --assistant opencode --assistant-timeout 120 \\
        --json-out /tmp/benchy-live/mini-swe-agent.json

The primary output deliberately omits prompts and raw CLI output. Use the trace
artifact id printed here and read it through the configured BENCHY_HOME.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchy.config import Settings  # noqa: E402
from benchy.context import AppContext  # noqa: E402


def _summary(source, agent_run, harness, trace: dict) -> dict:
    report = dict(trace.get("report") or {})
    assistant = dict(report.get("assistant") or trace.get("assistant") or {})
    comparison = dict(report.get("comparison") or {})
    gate_attempts = list(report.get("gate_attempts") or [])
    checks = [
        {
            "id": str(check.get("id") or check.get("gate_id") or ""),
            "required": bool(check.get("required", True)),
            "status": str(check.get("status") or ""),
            "detail": str(check.get("detail") or "")[:300],
        }
        for check in ((harness.gate_report or {}).get("checks") or [])
    ]
    return {
        "repo_url": source.repo_url,
        "commit": source.commit,
        "subdir": source.subdir,
        "harness_manifest_id": harness.manifest_id,
        "harness_status": harness.status.value,
        "unsupported_reason": harness.unsupported_reason,
        "confidence": harness.confidence,
        "assistant": {
            key: assistant.get(key)
            for key in (
                "selected",
                "kind",
                "label",
                "available",
                "used",
                "status",
                "attempts",
                "repairs",
                "fallback",
                "reason",
                "pinned_version",
                "detected_version",
                "version_status",
            )
        },
        "assistant_calls": len([s for s in trace.get("steps") or [] if s.get("kind") == "assistant"]),
        "comparison": {
            key: comparison.get(key)
            for key in (
                "fallback_used",
                "same_as_baseline",
                "diff_count",
                "changed_fields",
                "assistant_confidence",
                "baseline_confidence",
            )
        },
        "gate_attempts": gate_attempts,
        "gate_repair_iterations": max(0, len(gate_attempts) - 1),
        "gates": checks,
        "agent_run_id": agent_run.agent_run_id,
        "trace_sha": agent_run.trace_sha,
        "agent_status": agent_run.status.value,
        "error": agent_run.error,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", required=True, help="isolated BENCHY_HOME")
    parser.add_argument("--repo", required=True, help="HTTPS URL, file://, or local path")
    parser.add_argument("--commit", default="")
    parser.add_argument("--subdir", default=".")
    parser.add_argument("--family", default="terminal-bench")
    parser.add_argument(
        "--assistant",
        default="opencode",
        choices=["deterministic", "builtin", "claude-code", "codex", "opencode"],
    )
    parser.add_argument("--assistant-command", default="")
    parser.add_argument("--assistant-model", default="")
    parser.add_argument("--assistant-base-url", default="")
    parser.add_argument("--assistant-version", default="")
    parser.add_argument("--assistant-home", default="")
    parser.add_argument("--assistant-timeout", type=int, default=120)
    parser.add_argument("--json-out", default="")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    settings = Settings.load(args.home)
    context = AppContext.create(settings)
    try:
        source = context.onboarding.resolve_source(
            project_id=context.project.project_id,
            repo_url=args.repo,
            commit=args.commit,
            subdir=args.subdir,
        )
        agent_run, harness = context.onboarding.start_scan(
            source_id=source.source_id,
            benchmark_family=args.family,
            assistant=args.assistant,
            assistant_options={
                key: value
                for key, value in {
                    "command": args.assistant_command,
                    "model": args.assistant_model,
                    "base_url": args.assistant_base_url,
                    "pinned_version": args.assistant_version,
                    "home": args.assistant_home,
                    "timeout_s": args.assistant_timeout or None,
                }.items()
                if value not in (None, "")
            },
        )
        trace = json.loads(context.artifacts.get_text(agent_run.trace_sha))
        summary = _summary(source, agent_run, harness, trace)
    finally:
        context.close()

    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    if args.json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        assistant = summary["assistant"]
        comparison = summary["comparison"]
        print(f"repo       {summary['repo_url']} @ {summary['commit']}")
        print(f"assistant  {assistant.get('label')} (used={assistant.get('used')})")
        print(
            f"version    pin={assistant.get('pinned_version')!r} "
            f"detected={assistant.get('detected_version')!r} "
            f"status={assistant.get('version_status')}"
        )
        print(f"fallback   {assistant.get('fallback') or '-'}")
        print(f"calls      {summary['assistant_calls']}  gate runs={len(summary['gate_attempts'])}")
        print(
            "proposal   "
            + ("same as deterministic baseline" if comparison.get("same_as_baseline") else
               f"differs: {', '.join(comparison.get('changed_fields') or [])}")
        )
        print(f"harness    {summary['harness_status']} ({summary['harness_manifest_id']})")
        for check in summary["gates"]:
            print(f"  [{check['status']:>4}] {check['id']}: {check['detail'][:120]}")
        if summary.get("unsupported_reason"):
            print(f"UNSUPPORTED: {summary['unsupported_reason']}")
        if summary.get("error"):
            print(f"ERROR: {summary['error']}")
    return 0 if summary["harness_status"] in {"gated", "frozen"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
