#!/usr/bin/env python3
"""Benchy demo harness — a tiny, real coding agent for the fixture suite.

It is deliberately small: one model call, parse a JSON file plan, apply it to the
workspace. It exercises the real path (harness -> per-trial gateway -> upstream),
headless exit, and workspace diff collection. It is a fixture, not a frontier
agent.
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import sys
import urllib.error
import urllib.request

PROMPT = """You are a precise coding agent working in a sandbox.
{task_hint}
Return ONLY JSON of the form {{"files": {{"relative/path": "exact contents"}}}}.
Do not include markdown fences.
"""


def log(message: str) -> None:
    print(f"[demo-harness] {message}", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Benchy fixture coding agent")
    parser.add_argument("--version", action="store_true", help="print version and exit")
    parser.add_argument("--help-agent", action="store_true", help="print help and exit")
    parser.add_argument("--instruction", default="", help="task instruction")
    parser.add_argument("--model", default=os.environ.get("BENCHY_MODEL", "fixture-model"))
    parser.add_argument("--workdir", default=os.environ.get("BENCHY_WORKDIR", "."))
    parser.add_argument("--max-steps", type=int, default=int(os.environ.get("BENCHY_MAX_STEPS", "4")))
    return parser.parse_args()


def chat(base_url: str, api_key: str, model: str, instruction: str) -> tuple[str, dict]:
    task_id = os.environ.get("BENCHY_TASK_ID", "")
    task_hint = f"Task id: BENCHY_TASK_ID={task_id}" if task_id else ""
    body = {
        "model": model,
        "temperature": 0,
        "messages": [
            {"role": "system", "content": PROMPT.format(task_hint=task_hint)},
            {"role": "user", "content": instruction},
        ],
    }
    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=data,
        method="POST",
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
    )
    log(f"model call model={model} base={base_url}")
    with urllib.request.urlopen(request, timeout=300) as response:
        payload = json.loads(response.read().decode("utf-8"))
    content = payload["choices"][0]["message"]["content"]
    return content, payload.get("usage") or {}


def extract_json(text: str) -> dict:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = [line for line in stripped.splitlines() if not line.strip().startswith("```")]
        stripped = "\n".join(lines).strip()
    return json.loads(stripped)


def safe_join(root: pathlib.Path, relative: str) -> pathlib.Path:
    target = (root / relative).resolve()
    if root.resolve() not in target.parents and target != root.resolve():
        raise ValueError(f"path escapes workspace: {relative}")
    return target


def main() -> int:
    args = parse_args()
    if args.version:
        print("demo-harness 1.0.0")
        return 0
    if args.help_agent:
        print("demo-harness: --instruction TEXT --model ID --workdir PATH")
        return 0

    base_url = os.environ.get("OPENAI_API_BASE") or os.environ.get("BENCHY_BASE_URL") or ""
    api_key = os.environ.get("OPENAI_API_KEY") or "benchy-gateway"
    if not base_url:
        print("demo-harness: OPENAI_API_BASE is not set", file=sys.stderr)
        return 2

    workdir = pathlib.Path(args.workdir).resolve()
    workdir.mkdir(parents=True, exist_ok=True)
    instruction = args.instruction or "Complete the task."
    log(f"task={os.environ.get('BENCHY_TASK_ID', 'unknown')} workdir={workdir}")
    try:
        content, usage = chat(base_url, api_key, args.model, instruction)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        print(f"demo-harness: model call failed ({exc.code}): {detail}", file=sys.stderr)
        return 3
    except Exception as exc:  # noqa: BLE001 - a harness must report and exit
        print(f"demo-harness: model call error: {exc}", file=sys.stderr)
        return 3

    log(
        "usage prompt=%s completion=%s"
        % (usage.get("prompt_tokens", "?"), usage.get("completion_tokens", "?"))
    )
    try:
        plan = extract_json(content)
        files = plan.get("files") or {}
    except Exception as exc:  # noqa: BLE001
        print(f"demo-harness: invalid model plan: {exc}", file=sys.stderr)
        return 4
    if not isinstance(files, dict):
        print("demo-harness: model plan has no files object", file=sys.stderr)
        return 4

    applied = 0
    for relative, text in files.items():
        target = safe_join(workdir, str(relative))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(text), encoding="utf-8")
        log(f"wrote {relative} ({len(str(text))} bytes)")
        applied += 1
    log(f"done; {applied} file(s) written")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
