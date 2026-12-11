"""E2b — the trial-time harness-tree assertion and its bundle evidence.

§1.4 surface 1: the harness tree a trial actually ran from is hashed at
``TrialState.READY`` and again at the transition into collecting. A moved tree
is ``HARNESS_TREE_MUTATED``: the trial is excluded, its verdict is ``ERROR``,
and it never enters the scored denominator. The assertion is recorded twice —
an ``overlay.tree_asserted`` event and ``report.json["integrity"]["harness_tree"]``
— and ``benchy verify`` checks it offline, with no store and no network.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from benchy.cli import main as cli_main
from benchy.config import Settings
from benchy.context import AppContext
from benchy.demo import ensure_demo_harness
from benchy.domain import HarnessRecord
from benchy.hashing import sha256_json
from benchy.onboarding.overlay import (
    overlay_artifact_bytes,
    overlay_metadata,
    write_overlay_file,
)
from benchy.states import FailureClass, TrialState, Verdict

BASE_IMAGE = "python:3.12-slim"
DRIFT_FILE = "drift-in-harness.txt"


@pytest.fixture
def process_context(tmp_path):
    settings = Settings.load(tmp_path / "home")
    settings.runtime = "process"
    settings.sim_delay = 0.0
    settings.max_workers = 2
    settings.auto_worker = False
    ctx = AppContext.create(settings, runtime="process", start_worker=False)
    try:
        yield ctx
    finally:
        ctx.close()


def _declared_overlay(context: AppContext, tmp_path: Path) -> dict:
    """A real §1.3 overlay block whose tar is stored content-addressed."""
    root = tmp_path / "overlay"
    write_overlay_file(
        root,
        "Dockerfile",
        f"FROM {BASE_IMAGE}\nRUN pip install --no-cache-dir six==1.16.0\n",
        base_image=BASE_IMAGE,
    )
    block = overlay_metadata(root, base_image=BASE_IMAGE)
    stored = context.artifacts.put_bytes(
        overlay_artifact_bytes(root),
        f"overlay-{block['digest'][:12]}.tar",
        "application/x-tar",
    )
    assert stored.sha256 == block["artifact_sha256"]
    return block


def _harness_record(
    context: AppContext,
    frozen: HarnessRecord,
    *,
    overlay: dict | None = None,
    drift: bool = False,
) -> HarnessRecord:
    """A frozen harness clone: optional declared overlay, optional drift.

    ``drift`` appends one shell command after the harness exits; the entrypoint
    runs with the harness directory as its cwd, so the file lands *inside* the
    tree the trial is measured from — the exact shape §1.4 must catch.
    """
    manifest = json.loads(json.dumps(frozen.manifest))
    metadata = manifest.setdefault("metadata", {})
    if overlay is not None:
        metadata["overlay"] = dict(overlay)
    else:
        metadata.pop("overlay", None)
    if drift:
        command = str(manifest["entrypoint"]["command_template"])
        manifest["entrypoint"]["command_template"] = (
            command + f" && printf 'drift\\n' > {DRIFT_FILE}"
        )
    record = HarnessRecord(
        manifest_id="harn_e2b_" + sha256_json(manifest)[:12],
        project_id=frozen.project_id,
        source_id=frozen.source_id,
        status=frozen.status,
        name=manifest["name"],
        version=manifest["version"],
        content_hash=sha256_json(manifest),
        manifest=manifest,
        gate_report=frozen.gate_report,
    )
    return context.store.save_harness(record)


def _run_one_trial(context: AppContext, harness: HarnessRecord):
    from benchy.benchmarks import ensure_builtins

    builtins = ensure_builtins(
        context.store, context.settings, context.project.project_id
    )
    bmv = builtins["terminal_bench"]
    run = context.runs.create(
        project_id=context.project.project_id,
        harness_manifest_id=harness.manifest_id,
        arms=[
            {
                "benchmark_version_id": bmv.benchmark_version_id,
                "model_ids": ["fixture-model"],
            }
        ],
        benchmark_version_id=bmv.benchmark_version_id,
        task_ids=["write-greeting"],
        trials_per_task=1,
        budget={"max_usd": 5.0, "max_prompt_tokens": 500_000},
        concurrency={"max_trials": 1, "max_per_node": 1},
        verification={"repeats": 1},
        retries={},
        metadata={},
    )
    context.runs.plan(run.run_id)
    context.runs.start(run.run_id)
    context.worker.drain(timeout_s=120)
    return context.store.get_run(run.run_id)


def _events(bundle: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in (bundle / "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def _verify_offline(tmp_path: Path, bundle: Path) -> tuple[int, str, str]:
    """Run the real ``benchy verify`` CLI against a fresh (empty) home."""
    import io
    from contextlib import redirect_stderr, redirect_stdout

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = cli_main(
            ["verify", "--home", str(tmp_path / "verify-home"), str(bundle)]
        )
    return code, out.getvalue(), err.getvalue()


def _rewrite_manifest(bundle: Path, manifest: dict) -> None:
    """Re-seal a tampered copy with the same digest scheme the product uses."""
    payload = {key: value for key, value in manifest.items() if key != "digest"}
    manifest["digest"] = sha256_json(payload)
    (bundle / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def test_verify_bundle_reports_each_overlay_evidence_error(process_context, tmp_path):
    """The three additive errors are reachable and individually named."""
    import shutil

    context = process_context
    frozen = ensure_demo_harness(context)
    overlay = _declared_overlay(context, tmp_path)
    harness = _harness_record(context, frozen, overlay=overlay)
    run = _run_one_trial(context, harness)
    bundle = Path(run.recovery["bundle"]["path"])
    assert _verify_offline(tmp_path, bundle)[0] == 0

    missing = tmp_path / "tampered-missing"
    shutil.copytree(bundle, missing)
    manifest = json.loads((missing / "manifest.json").read_text(encoding="utf-8"))
    manifest["artifacts"] = [
        item for item in manifest["artifacts"] if item["kind"] != "overlay"
    ]
    _rewrite_manifest(missing, manifest)
    code, _out, err = _verify_offline(tmp_path, missing)
    assert code != 0 and "overlay_artifact_missing" in err

    mismatched = tmp_path / "tampered-digest"
    shutil.copytree(bundle, mismatched)
    manifest = json.loads((mismatched / "manifest.json").read_text(encoding="utf-8"))
    manifest["summary"]["integrity"]["harness_tree"]["overlay_digest"] = "0" * 64
    _rewrite_manifest(mismatched, manifest)
    code, _out, err = _verify_offline(tmp_path, mismatched)
    assert code != 0 and "overlay_digest_mismatch" in err

    unasserted = tmp_path / "tampered-assertion"
    shutil.copytree(bundle, unasserted)
    manifest = json.loads((unasserted / "manifest.json").read_text(encoding="utf-8"))
    manifest["summary"]["integrity"].pop("harness_tree")
    _rewrite_manifest(unasserted, manifest)
    code, _out, err = _verify_offline(tmp_path, unasserted)
    assert code != 0 and "harness_tree_assertion_missing" in err



def test_harness_tree_byte_identical_after_trial_and_assertion_is_in_bundle(
    process_context, tmp_path, capsys
):
    context = process_context
    frozen = ensure_demo_harness(context)
    overlay = _declared_overlay(context, tmp_path)

    # --- clean fixture: the harness tree does not move --------------------
    clean = _harness_record(context, frozen, overlay=overlay)
    run = _run_one_trial(context, clean)
    trial = context.store.list_trials(run.run_id)[0]
    tree = trial.verification["harness_tree"]

    assert tree["surface"] == "harness"
    assert tree["harness_tree_before"] == tree["harness_tree_after"], tree
    assert len(tree["harness_tree_before"]) == 64
    assert tree["identical"] is True
    assert tree["overlay_digest"] == overlay["digest"]

    bundle = Path(run.recovery["bundle"]["path"])
    asserted = [event for event in _events(bundle) if event["kind"] == "overlay.tree_asserted"]
    assert asserted, "the bundle must carry the overlay.tree_asserted event"
    data = asserted[-1]["data"]
    assert data["harness_tree_before"] == tree["harness_tree_before"]
    assert data["harness_tree_after"] == tree["harness_tree_after"]
    assert data["identical"] is True
    assert data["overlay_digest"] == overlay["digest"]

    report = json.loads((bundle / "report.json").read_text(encoding="utf-8"))
    integrity = report["integrity"]["harness_tree"]
    assert integrity["identical"] is True
    assert integrity["harness_tree_before"] == integrity["harness_tree_after"]
    assert integrity["overlay_digest"] == overlay["digest"]

    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["harness"]["overlay"]["digest"] == overlay["digest"]
    overlay_artifacts = [
        item for item in manifest["artifacts"] if item["kind"] == "overlay"
    ]
    assert len(overlay_artifacts) == 1
    assert overlay_artifacts[0]["sha256"] == overlay["artifact_sha256"]
    assert (bundle / "artifacts" / overlay_artifacts[0]["sha256"]).exists()

    code, out, err = _verify_offline(tmp_path, bundle)
    assert code == 0, err
    assert "OK" in out
    capsys.readouterr()  # drain anything the CLI wrote outside the redirect

    # --- mutating fixture: one file is written inside the harness tree ----
    drifting = _harness_record(context, frozen, overlay=overlay, drift=True)
    run = _run_one_trial(context, drifting)
    trial = context.store.list_trials(run.run_id)[0]

    assert trial.state is TrialState.DEAD
    assert trial.excluded is True
    assert trial.failure_class is FailureClass.HARNESS_TREE_MUTATED
    assert trial.verdict is Verdict.ERROR
    assert trial.verdict is not Verdict.FAIL
    mutated = trial.verification["harness_tree"]
    assert mutated["identical"] is False
    assert mutated["harness_tree_before"] != mutated["harness_tree_after"]
    assert DRIFT_FILE in mutated["changed_paths"]
    assert mutated["surface"] == "harness"
    assert mutated["harness_dir"]

    report = context.store.get_report(run.run_id)["json"]
    assert report["denominator"]["excluded"] == 1
    assert report["denominator"]["scored"] == 0
    assert report["denominator"]["failed"] == 0
    assert report["integrity"]["harness_tree"]["identical"] is False
    assert report["exclusions"][0]["failure_class"] == "HARNESS_TREE_MUTATED"
    assert DRIFT_FILE in report["exclusions"][0]["evidence"]["changed_paths"]

    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    code, out, err = _verify_offline(tmp_path, bundle)
    assert code != 0
    assert "harness_tree_assertion_missing" in err
    assert "OK" not in out
