from __future__ import annotations

import json
import os
from pathlib import Path

from benchy.hashing import canonical_json, sha256_bytes, sha256_json


def test_bundle_verifies_and_contains_repeats_and_cost_truth(context, run_factory):
    run = run_factory(models=["mystery-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    final = context.store.get_run(run.run_id)
    bundle = Path(final.recovery["bundle"]["path"])
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    assert result.artifacts_checked > 5
    manifest = json.loads((bundle / "manifest.json").read_text())
    assert manifest["summary"]["verification"]["repeats_per_trial"] == 2
    assert manifest["summary"]["cost"]["price_known"] is False
    assert manifest["summary"]["cost"]["display"] == "unknown"
    assert (bundle / "events.jsonl").exists()
    assert (bundle / "report.md").exists()
    assert (bundle / "report.json").exists()
    assert (bundle / "report.html").exists()
    assert (bundle / "verification.json").exists()
    assert "benchy verify" in (bundle / "reproduce.txt").read_text()


def test_tampering_one_byte_fails_verification(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=40)
    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    artifact = next((bundle / "artifacts").iterdir())
    data = bytearray(artifact.read_bytes())
    data[0] ^= 1
    artifact.write_bytes(bytes(data))
    result = context.evidence.verify_bundle(bundle)
    assert not result.ok
    assert any("hash mismatch" in error or "size mismatch" in error for error in result.errors)


def test_manifest_and_report_tampering_fail(context, run_factory):
    run = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=40)
    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest["summary"]["denominator"]["passed"] = 999
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    result = context.evidence.verify_bundle(bundle)
    assert not result.ok
    assert any("digest mismatch" in error for error in result.errors)

    # A fresh run: tamper only the root report (its hash is in the manifest).
    run2 = run_factory(tasks=["add-two-numbers"])
    context.worker.drain(timeout_s=40)
    bundle2 = Path(context.store.get_run(run2.run_id).recovery["bundle"]["path"])
    (bundle2 / "report.md").write_text("# fake report\n")
    result2 = context.evidence.verify_bundle(bundle2)
    assert not result2.ok
    assert any("report.md" in error for error in result2.errors)


def test_secret_scan_rejects_a_configured_secret_in_a_bundle(context, settings, tmp_path, monkeypatch):
    monkeypatch.setenv("BENCHY_TEST_SECRET", "supersecretvalue123")
    bundle = tmp_path / "bundle"
    (bundle / "artifacts").mkdir(parents=True)
    data = b"leaked supersecretvalue123 in a log\n"
    sha = sha256_bytes(data)
    (bundle / "artifacts" / sha).write_bytes(data)
    (bundle / "events.jsonl").write_text("")
    manifest = {
        "bundle_format": "benchy/1",
        "schema_version": 1,
        "run_id": "run_secret",
        "spec": {
            "arms": [
                {"model": {"api_key_ref": "env://BENCHY_TEST_SECRET", "model_id": "x"}}
            ]
        },
        "artifacts": [
            {"name": "log", "sha256": sha, "size": len(data), "media_type": "text/plain", "kind": "log"}
        ],
        "events_sha256": sha256_bytes(b""),
        "reports": {},
    }
    manifest["digest"] = sha256_json(manifest)
    (bundle / "manifest.json").write_text(json.dumps(manifest))
    result = context.evidence.verify_bundle(bundle, check_secrets=True)
    assert not result.ok
    assert any("secret value" in error for error in result.errors)


def test_bundle_manifest_names_every_trial_artifact_after_its_own_trial(context, run_factory):
    # Same task, two trials: the simulated agent writes identical bytes, so the
    # trials share blob shas under different names. Every name must still belong
    # to the run that recorded it, or the bundle verifies while citing the wrong
    # trial (the `artifacts` row keeps only the first name a sha was stored under).
    run = run_factory(tasks=["write-greeting"], trials_per_task=2)
    context.worker.drain(timeout_s=60)
    trials = context.store.list_trials(run.run_id)
    assert len(trials) == 2
    rows = context.store.list_artifacts(run.run_id)
    names = [row["name"] for row in rows]
    shared = {
        row["sha256"]
        for row in rows
        if len({other["name"] for other in rows if other["sha256"] == row["sha256"]}) > 1
    }
    assert shared, "fixture precondition: the two trials share artifact bytes"

    trial_ids = {trial.trial_id for trial in trials}
    for trial in trials:
        assert any(name.startswith(f"trial/{trial.trial_id}/") for name in names), (
            trial.trial_id,
            names,
        )
    for name in names:
        if name.startswith("trial/"):
            assert name.split("/")[1] in trial_ids, name
    assert len(names) == len(set(names)), names

    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors  # hashes are fine; the defect is attribution
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest_names = [entry["name"] for entry in manifest["artifacts"]]
    assert sorted(manifest_names) == sorted(names)
    assert len(manifest_names) == len(set(manifest_names)), manifest_names


def test_retried_trial_keeps_one_name_per_artifact(context, run_factory, monkeypatch):
    # A trial can run twice: attempt 1 fails after collection (a transport error
    # retries the trial), attempt 2 verifies for real. The gateway transcript
    # grows between attempts, so both payloads are stored under the same trial
    # id with different bytes. Without the attempt in the name the manifest
    # lists one artifact name twice and `benchy verify` cannot resolve which
    # bytes the name means -- the hosted flake was exactly this (17 names, 16
    # unique, in a 2-trial run).
    real_run = context.executor.verifier.run
    calls = {"n": 0}

    def fail_first_attempt(**kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transport error after collection (test)")
        return real_run(**kwargs)

    monkeypatch.setattr(context.executor.verifier, "run", fail_first_attempt)
    run = run_factory(tasks=["write-greeting"])
    context.worker.drain(timeout_s=60)
    trials = context.store.list_trials(run.run_id)
    assert len(trials) == 1
    assert trials[0].attempts == 2, trials[0].attempts  # precondition: retried
    trial_id = trials[0].trial_id

    rows = context.store.list_artifacts(run.run_id)
    names = [row["name"] for row in rows]
    assert len(names) == len(set(names)), names
    assert any(name.startswith(f"trial/{trial_id}/attempt-2/") for name in names), names

    bundle = Path(context.store.get_run(run.run_id).recovery["bundle"]["path"])
    result = context.evidence.verify_bundle(bundle)
    assert result.ok, result.errors
    manifest = json.loads((bundle / "manifest.json").read_text())
    manifest_names = [entry["name"] for entry in manifest["artifacts"]]
    assert sorted(manifest_names) == sorted(names)
    assert len(manifest_names) == len(set(manifest_names)), manifest_names


def test_unknown_price_never_renders_known_zero(context, run_factory):
    run = run_factory(models=["mystery-model"], tasks=["write-greeting"])
    context.worker.drain(timeout_s=40)
    report = context.store.get_report(run.run_id)["json"]
    md = context.store.get_report(run.run_id)["md"]
    assert report["cost"]["display"] == "unknown"
    cost_section = md.split("## Cost truth")[1].split("##")[0]
    assert "Evaluated agent: **unknown**" in cost_section
    assert "not $0.00" in cost_section
    assert report["integrity"]["unknown_prices_are_known_zero"] == 0
