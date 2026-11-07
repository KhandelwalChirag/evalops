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
