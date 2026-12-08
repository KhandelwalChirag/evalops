"""OSS-019 docs contract: documented paths, commands, and example evidence.

These tests are intentionally static and offline. They protect the launch docs
from drifting away from the CLI and from shipping placeholder evidence:

- every file/image the newcomer docs reference exists;
- every top-level (and nested) ``benchy`` command named in README/QUICKSTART is
  a real parser command;
- the committed example bundles verify offline and match their report;
- the limitations and launch post cover the claims they are allowed to make.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "docs"
IMAGES = DOCS / "benchy" / "images"
EXAMPLE_BUNDLE = DOCS / "example-run" / "cargo-flight-dispatch-canary"
WEBSITE_DEMO = ROOT / "website" / "demo" / "bundle"

NEWCOMER_DOCS = [
    ROOT / "README.md",
    DOCS / "QUICKSTART.md",
    DOCS / "CLI.md",
    DOCS / "RUNTIME.md",
    DOCS / "CONSOLE.md",
    DOCS / "LIMITATIONS.md",
    DOCS / "EXAMPLE-REPORT.md",
    DOCS / "LAUNCH-POST.md",
    DOCS / "DOCS-VERIFICATION.md",
    DOCS / "benchy" / "README.md",
    DOCS / "benchy" / "12-web-ux.md",
]


def _strip_fences(text: str) -> str:
    return re.sub(r"```.*?```", "", text, flags=re.DOTALL)


def _markdown_targets(text: str) -> list[str]:
    targets: list[str] = []
    for raw in re.findall(r"!?\[[^\]]*\]\(([^)]+)\)", _strip_fences(text)):
        target = raw.strip().split(" ")[0]
        if not target or target.startswith(("#", "http://", "https://", "mailto:", "data:")):
            continue
        targets.append(target)
    return targets


def test_every_newcomer_doc_exists() -> None:
    for path in NEWCOMER_DOCS:
        assert path.exists(), path


def test_relative_links_resolve_in_newcomer_docs() -> None:
    missing: list[str] = []
    for path in NEWCOMER_DOCS:
        for target in _markdown_targets(path.read_text(encoding="utf-8")):
            if "<" in target or "$" in target or "?" in target:
                continue
            resolved = (path.parent / target.split("#")[0]).resolve()
            if not resolved.exists():
                missing.append(f"{path.relative_to(ROOT)} -> {target}")
    assert missing == [], missing


def test_guided_flow_assets_are_real_captures() -> None:
    pngs = [
        "guided-setup-review.png",
        "guided-setup-phases.png",
        "guided-run.png",
        "guided-evidence.png",
    ]
    for name in pngs:
        data = (IMAGES / name).read_bytes()
        assert data.startswith(b"\x89PNG\r\n\x1a\n"), f"{name} is not a PNG"
        width = int.from_bytes(data[16:20], "big")
        height = int.from_bytes(data[20:24], "big")
        assert width >= 1200 and height >= 800, (name, width, height)
        assert len(data) > 50_000, f"{name} looks like a placeholder"

    gif = (IMAGES / "guided-setup-flow.gif").read_bytes()
    assert gif[:6] in {b"GIF87a", b"GIF89a"}
    assert len(gif) > 500_000, "guided GIF looks like a placeholder"


def _subcommands(parser, path: tuple[str, ...] = ()) -> set[tuple[str, ...]]:
    import argparse

    found: set[tuple[str, ...]] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                found.add(path + (name,))
                found |= _subcommands(sub, path + (name,))
    return found


def test_documented_benchy_commands_exist() -> None:
    from benchy.cli import build_parser

    known = _subcommands(build_parser())
    top_level = {item[0] for item in known}
    assert {"up", "demo", "doctor", "clean", "verify", "run", "ci"} <= top_level

    documented: set[tuple[str, ...]] = set()
    command = re.compile(r"^[a-z][a-z0-9-]*$")
    for path in (ROOT / "README.md", DOCS / "QUICKSTART.md"):
        text = _strip_fences(path.read_text(encoding="utf-8"))
        # Fence stripping removes the command examples; use the raw text for
        # command extraction but keep inline prose commands out of scope.
        raw = path.read_text(encoding="utf-8")
        for line in raw.splitlines():
            stripped = line.strip()
            if not stripped.startswith("benchy "):
                continue
            tokens = stripped.split()
            if len(tokens) < 2 or not command.match(tokens[1]):
                continue
            documented.add((tokens[1].rstrip(":"),))
            if len(tokens) > 2 and command.match(tokens[2]):
                documented.add((tokens[1], tokens[2].rstrip(":")))
        assert text  # keep the stripped document referenced

    unknown = sorted(
        item for item in documented if item not in known and item not in top_level
    )
    assert unknown == [], f"documented but not implemented: {unknown}"


def test_docs_name_the_async_phases_and_concurrency_provenance() -> None:
    quickstart = (DOCS / "QUICKSTART.md").read_text(encoding="utf-8")
    for phase in ("resolving", "cloning", "gates", "freeze", "plan", "queued"):
        assert phase in quickstart, phase
    for provenance in ("recommended", "explicit", "default"):
        assert provenance in quickstart, provenance
    assert "max_workers" in quickstart
    assert "proposal_only" in quickstart


def test_limitations_cover_what_this_is_not() -> None:
    text = (DOCS / "LIMITATIONS.md").read_text(encoding="utf-8")
    for term in (
        "hosted SaaS",
        "mid-trial resume",
        "native Windows",
        "WSL2",
        "multi-container",
        "docker-compose",
        "real agent PASS",
        "No real agent PASS",
    ):
        assert term.lower() in text.lower(), term
    assert "LIMITS.md" in text  # the older kernel limit list is linked, not hidden


def test_launch_post_links_evidence_and_limits() -> None:
    text = (DOCS / "LAUNCH-POST.md").read_text(encoding="utf-8")
    for term in (
        "EXAMPLE-REPORT.md",
        "LIMITATIONS.md",
        "HARNESS-MATRIX.md",
        "BENCHMARK-TRIAGE.md",
        "DOCS-VERIFICATION.md",
        "No real agent PASS yet",
        "cargo-flight-dispatch",
        "14 artifacts verified",
    ):
        assert term in text, term


def test_example_report_matches_the_committed_bundle() -> None:
    text = (DOCS / "EXAMPLE-REPORT.md").read_text(encoding="utf-8")
    assert "run_f76354d9ed14a6e5" in text
    assert "113f341be295d7e801aec213f946156f7ecfb278a7912795216a4aa607067fad" in text

    report = json.loads((EXAMPLE_BUNDLE / "report.json").read_text(encoding="utf-8"))
    denominator = report["denominator"]
    assert denominator == {
        "attempted": 1,
        "excluded": 0,
        "failed": 1,
        "passed": 0,
        "pending": 0,
        "score": 0.0,
        "score_display": "0.0%",
        "scored": 1,
        "terminal": 1,
        "exclusion_rate": 0.0,
    }
    assert report["verification"]["repeats_per_trial"] == 2
    assert report["cost"]["price_known"] is False
    assert report["cost"]["unknown_price_calls"] == 27


def _bundle_run(bundle: Path) -> dict:
    report = json.loads((bundle / "report.json").read_text(encoding="utf-8"))
    return report["run"]


def _recorded_reproduce_command(bundle: Path) -> str:
    """The reproduce command implied by the bundle's recorded run summary."""
    run = _bundle_run(bundle)
    model_refs = list(
        dict.fromkeys(
            (
                f"{model['endpoint_id']}::{model['model_id']}"
                if model.get("endpoint_id")
                else model["model_id"]
            )
            for model in run["models"]
        )
    )
    return (
        f"benchy run start --harness {run['harness_manifest_id']} "
        f"--benchmark {run['benchmark_version_id']} "
        f"--tasks {','.join(run['task_ids'])} "
        f"--model {','.join(model_refs)} "
        f"--trials {run['trials_per_task']}"
    )


def test_committed_bundles_document_a_replayable_command() -> None:
    """reproduce.txt and report.md must carry the flags the recorded run needs.

    ``benchy run start`` requires ``--model`` (argparse exits 2 without it) and
    ``--trials`` changes the denominator, so a line missing either cannot replay
    the measurement. The pre-2026-12-04 bundles shipped exactly such a line
    because this contract only checked ids, digests, and the denominator.
    """
    from benchy.cli import build_parser

    parser = build_parser()
    for bundle in (EXAMPLE_BUNDLE, WEBSITE_DEMO):
        run = _bundle_run(bundle)
        expected = _recorded_reproduce_command(bundle)
        assert "env://" not in expected
        assert "api_key_ref" not in expected

        assert (bundle / "reproduce.txt").read_text(encoding="utf-8").splitlines() == [
            "benchy verify .",
            expected,
        ], f"{bundle.name}/reproduce.txt does not carry the replayable command"
        for name in ("report.md", "report.html"):
            assert expected in (bundle / name).read_text(encoding="utf-8"), (
                f"{bundle.name}/{name} does not document the replayable command"
            )

        # Prove the published line is accepted by the real parser: this is the
        # exact check that failed (exit 2) on the drift this test guards.
        args = parser.parse_args(shlex.split(expected)[1:])
        assert args.harness == run["harness_manifest_id"]
        assert args.benchmark == run["benchmark_version_id"]
        assert args.tasks == ",".join(run["task_ids"])
        assert args.model == expected.split("--model ")[1].split(" ")[0]
        assert args.trials == run["trials_per_task"]


def _verify(bundle: Path, tmp_path: Path) -> dict:
    env = dict(os.environ)
    env["BENCHY_HOME"] = str(tmp_path / "home")
    result = subprocess.run(
        [sys.executable, "-m", "benchy", "verify", str(bundle), "--json"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(result.stdout)


def test_committed_example_bundles_verify_offline(tmp_path: Path) -> None:
    example = _verify(EXAMPLE_BUNDLE, tmp_path)
    assert example["ok"] is True
    assert example["artifacts_checked"] == 14
    assert example["errors"] == []

    demo = _verify(WEBSITE_DEMO, tmp_path)
    assert demo["ok"] is True
    assert demo["artifacts_checked"] == 18
    assert demo["errors"] == []


def test_website_copy_matches_the_install_and_setup_path() -> None:
    docs = (ROOT / "website" / "docs" / "index.html").read_text(encoding="utf-8")
    landing = (ROOT / "website" / "index.html").read_text(encoding="utf-8")
    for text in (docs, landing):
        assert "install.sh" in text
    assert "Start evaluation" in docs
    assert "Run the 2-task demo" not in docs
    assert "resolving" in docs and "queued" in docs
    assert "docs/LIMITATIONS.md" in docs
