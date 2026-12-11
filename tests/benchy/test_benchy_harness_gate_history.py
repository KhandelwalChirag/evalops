"""A re-gate appends a gate attempt; it never rewrites the record it judges.

The regression this file pins: `harnesses` was written with `INSERT OR REPLACE`,
so a failed re-probe on the same manifest content replaced the `GATED` row --
including the `created_at` and `gate_report_json` that every run bound to that
content hash had been measured under. `benchy run show` then printed a rejected
harness next to a 3/3 PASS run.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from benchy.api import _run_public
from benchy.domain import HarnessRecord
from benchy.gate_diagnostics import INFRA, MANIFEST, classify_gate_report
from benchy.states import ManifestStatus

HARNESS_ID = "harn_d33e3be0393d"
CONTENT_HASH = "d33e3be0393d2291601161750766a98ac3db4d9ff30fa50538a129cfc0328308"
OTHER_HASH = "1" * 64

GATE_IDS = (
    "clone",
    "resources_declared",
    "install",
    "build_reproducible",
    "headless_boot",
    "one_task",
    "gateway_transcript",
    "clean_exit",
    "no_task_mutation",
)

# The 19:32 re-probe from the card: the box was killed (SIGKILL/OOM) and the
# container the later gates wanted was already gone.
INFRA_FAILURE = {
    "install": "install failed: exit 137: ",
    "build_reproducible": "reproducibility probe failed: exit 137: ",
    "headless_boot": (
        "headless boot exited 1: Error response from daemon: "
        "No such container: 96c47b22dd408bf1a93"
    ),
    "one_task": "skipped: install gate failed",
    "gateway_transcript": "0 model call(s) observed by the per-trial gateway",
}

# A broken manifest: the install itself is wrong.
MANIFEST_FAILURE = {
    "install": "install failed: exit 1: npm ERR! Missing script: bootstrap",
    "build_reproducible": "reproducibility probe failed: the built tree differs",
    "one_task": "skipped: install gate failed",
}


def _report(*, created_at: float, failing: dict[str, str] | None = None) -> dict:
    failing = failing or {}
    return {
        "schema_version": 1,
        "manifest_id": HARNESS_ID,
        "checks": [
            {
                "id": gate_id,
                "required": True,
                "status": "fail" if gate_id in failing else "pass",
                "detail": failing.get(gate_id, ""),
                "evidence": "",
                "duration_s": 0.0,
            }
            for gate_id in GATE_IDS
        ],
        "verdict": "fail" if failing else "pass",
        "created_at": created_at,
    }


def _record(
    context,
    *,
    status: ManifestStatus,
    report: dict,
    created_at: float,
    content_hash: str = CONTENT_HASH,
) -> HarnessRecord:
    return HarnessRecord(
        manifest_id=HARNESS_ID,
        project_id=context.project.project_id,
        source_id="",
        status=status,
        name="mini-swe-agent",
        version="2.4.6",
        content_hash=content_hash,
        manifest={"name": "mini-swe-agent", "version": "2.4.6"},
        gate_report=report,
        confidence=0.9,
        created_at=created_at,
    )


def test_a_rejected_regate_never_rewrites_the_gated_record(context):
    gated_at = 1_796_820_498.0
    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.GATED,
            report=_report(created_at=gated_at),
            created_at=gated_at,
        )
    )

    # 74 minutes later, the same content is probed again and the box dies.
    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.REJECTED,
            report=_report(created_at=gated_at + 4_471, failing=MANIFEST_FAILURE),
            created_at=gated_at + 4_471,
        )
    )

    stored = context.store.get_harness(HARNESS_ID)
    assert stored.status is ManifestStatus.GATED
    assert stored.created_at == gated_at
    assert stored.gate_report["verdict"] == "pass"
    assert all(c["status"] == "pass" for c in stored.gate_report["checks"])

    attempts = context.store.list_harness_gate_attempts(HARNESS_ID)
    assert [a["verdict"] for a in attempts] == ["pass", "fail"]
    assert [a["failure_class"] for a in attempts] == ["", MANIFEST]
    assert attempts[-1]["report"]["verdict"] == "fail"


def test_a_run_reads_the_harness_status_it_was_measured_under(
    context, frozen_harness, run_factory
):
    run = run_factory(start=False)
    measured = context.store.get_harness(frozen_harness.manifest_id)
    assert measured.status is ManifestStatus.FROZEN

    # The re-probe that caused the card: same manifest id, same content hash.
    context.store.save_harness(
        replace(
            frozen_harness,
            status=ManifestStatus.REJECTED,
            gate_report=_report(
                created_at=(measured.frozen_at or measured.created_at) + 4_471,
                failing=INFRA_FAILURE,
            ),
        )
    )

    after = context.store.get_harness(frozen_harness.manifest_id)
    assert after.status is ManifestStatus.FROZEN
    assert after.created_at == measured.created_at
    assert after.frozen_at == measured.frozen_at
    assert after.gate_report["verdict"] == "pass"

    # `benchy run show` reads the harness through this projection.
    public = _run_public(context, context.store.get_run(run.run_id))
    assert public["harness"]["status"] == ManifestStatus.FROZEN.value

    # The re-probe is retained, as an attempt classified as infrastructure.
    attempts = context.store.list_harness_gate_attempts(frozen_harness.manifest_id)
    assert [a["verdict"] for a in attempts] == ["pass", "fail"]
    assert attempts[-1]["failure_class"] == INFRA


def test_an_infra_failure_leaves_the_record_proposed_pending_a_real_gate(context):
    from benchy.onboarding.service import status_for_gate_report

    report = _report(created_at=3_000.0, failing=INFRA_FAILURE)

    status = status_for_gate_report(report, passed=False)
    assert status is ManifestStatus.PROPOSED

    context.store.save_harness(
        _record(context, status=status, report=report, created_at=3_000.0)
    )

    stored = context.store.get_harness(HARNESS_ID)
    assert stored.status is ManifestStatus.PROPOSED
    assert stored.status is not ManifestStatus.REJECTED
    (attempt,) = context.store.list_harness_gate_attempts(HARNESS_ID)
    assert attempt["failure_class"] == INFRA
    assert attempt["verdict"] == "fail"
    # A manifest that was never gated still cannot be frozen.
    with pytest.raises(Exception):
        context.onboarding.freeze(HARNESS_ID)


def test_an_infra_failure_does_not_promote_a_rejected_manifest(context):
    from benchy.onboarding.service import status_for_gate_report

    rejected_at = 2_000.0
    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.REJECTED,
            report=_report(created_at=rejected_at, failing=MANIFEST_FAILURE),
            created_at=rejected_at,
        )
    )

    infra = _report(created_at=3_000.0, failing=INFRA_FAILURE)
    context.store.save_harness(
        _record(
            context,
            status=status_for_gate_report(infra, passed=False),
            report=infra,
            created_at=3_000.0,
        )
    )

    stored = context.store.get_harness(HARNESS_ID)
    assert stored.status is ManifestStatus.REJECTED
    assert stored.gate_report["created_at"] == rejected_at


def test_a_manifest_failure_still_rejects_and_a_pass_still_gates(context):
    from benchy.onboarding.service import status_for_gate_report

    assert status_for_gate_report(_report(created_at=1.0), passed=True) is ManifestStatus.GATED
    manifest_report = _report(created_at=3_000.0, failing=MANIFEST_FAILURE)
    assert status_for_gate_report(manifest_report, passed=False) is ManifestStatus.REJECTED

    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.REJECTED,
            report=manifest_report,
            created_at=3_000.0,
        )
    )
    assert context.store.get_harness(HARNESS_ID).status is ManifestStatus.REJECTED
    (attempt,) = context.store.list_harness_gate_attempts(HARNESS_ID)
    assert attempt["failure_class"] == MANIFEST


def test_an_edited_manifest_still_replaces_the_gated_row(context):
    gated_at = 1_000.0
    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.GATED,
            report=_report(created_at=gated_at),
            created_at=gated_at,
        )
    )

    # Same manifest id, edited install: a different content hash, so a real
    # rejection of the new content is allowed to land.
    context.store.save_harness(
        _record(
            context,
            status=ManifestStatus.REJECTED,
            report=_report(created_at=2_000.0, failing=MANIFEST_FAILURE),
            created_at=2_000.0,
            content_hash=OTHER_HASH,
        )
    )

    stored = context.store.get_harness(HARNESS_ID)
    assert stored.status is ManifestStatus.REJECTED
    assert stored.content_hash == OTHER_HASH


def test_the_infra_signatures_stay_narrow():
    """Pins what INFRA_SIGNATURES must *not* match.

    An install that dies with ``exit 1`` and an npm error is a broken manifest,
    not a dead box: widening the OOM signature (``exit 137``) to ``exit 1``
    would excuse a real rejection as infrastructure, so this case has to stay
    ``manifest`` even though it is the *only* failing check.
    """
    report = _report(
        created_at=1.0,
        failing={"install": "install failed: exit 1: npm ERR! Missing script: bootstrap"},
    )
    assert classify_gate_report(report) == MANIFEST


def test_gate_classification_needs_every_independent_check_to_be_infra():
    assert classify_gate_report(_report(created_at=1.0, failing=INFRA_FAILURE)) == INFRA
    # One manifest-shaped failure is enough to call the manifest bad.
    mixed = dict(INFRA_FAILURE)
    mixed["build_reproducible"] = "reproducibility probe failed: the built tree differs"
    assert classify_gate_report(_report(created_at=1.0, failing=mixed)) == MANIFEST
    # Evidence that is only consequential does not excuse a rejection.
    consequential = {"one_task": "skipped: install gate failed"}
    assert classify_gate_report(_report(created_at=1.0, failing=consequential)) == MANIFEST
    assert classify_gate_report({}) == MANIFEST
