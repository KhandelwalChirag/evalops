"""One home, one worker, one build — and a bundle that can prove which one.

Two failure modes were observed together on 2026-12-09 (t_84f3c7ef):

* a second ``benchy up`` from the shared checkout started against the service
  home, revoked the live worker's leases as "worker restarted" (``LEASE_LOST``),
  and finalised three of five arms with pre-``#110`` code;
* the bundles said nothing about which build executed them, so ``benchy verify``
  passed and ``compare`` refused with an inscrutable reason.

These tests pin the three defences: a second worker is refused, a run is not
enqueued for (or finalised by) another build, and the report names both builds.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from benchy import build_info, demo
from benchy.config import Settings
from benchy.context import AppContext
from benchy.errors import Conflict
from benchy.planted import run_planted_failure
from benchy.report import build_summary
from evalops.report.compare import compare_runs


def _two_contexts(settings: Settings) -> tuple[AppContext, AppContext]:
    first = AppContext.create(settings, runtime="simulated", start_worker=False)
    second = AppContext.create(settings, runtime="simulated", start_worker=False)
    return first, second


def _foreign_worker(context: AppContext, *, commit: str = "f" * 40) -> dict:
    """Register a live worker built from another checkout (as another process)."""
    build = {
        "commit": commit,
        "dirty": False,
        "checkout": "shared-checkout",
        "version": "0.0.0-old",
        "source": "git",
    }
    context.store.register_worker(
        worker_key="elsewhere:4242:1",
        host="elsewhere",
        pid=4242,
        holder_id="worker_local_1",
        build=build,
        ttl_s=600,
    )
    return {
        "worker_key": "elsewhere:4242:1",
        "host": "elsewhere",
        "pid": 4242,
        "holder_id": "worker_local_1",
        "build": build,
    }


# -- one worker per home ---------------------------------------------------


def test_a_second_worker_on_one_home_is_refused(settings):
    first, second = _two_contexts(settings)
    try:
        first.worker.start()
        with pytest.raises(Conflict) as refused:
            second.worker.claim_home()
        detail = str(refused.value)
        assert "another benchy worker is executing this home" in detail
        # The refusal must name the process to stop, not just say "no".
        assert str(os.getpid()) in detail
        assert "LEASE_LOST" in detail
        # The refused worker must not have registered itself as the owner.
        live = second.store.live_workers(ttl_s=600, host=second.worker.host)
        assert [w["worker_key"] for w in live] == [first.worker.worker_key]
    finally:
        first.worker.stop()
        second.close()
        first.close()


def test_stopping_a_worker_frees_the_home(settings):
    first, second = _two_contexts(settings)
    try:
        first.worker.start()
        first.worker.stop()
        # No live worker remains, so the next process may take the home.
        second.worker.claim_home()
        assert second.store.live_workers(ttl_s=600, host=second.worker.host)
    finally:
        second.worker.stop()
        second.close()
        first.close()


def test_a_drain_owns_the_home_while_it_runs(settings, monkeypatch):
    """A CLI drain is a worker: a `benchy up` starting mid-drain is refused."""
    first, second = _two_contexts(settings)
    seen: dict = {}

    def fake_drain(timeout_s: float) -> None:
        seen["live"] = first.store.live_workers(ttl_s=600, host=first.worker.host)
        with pytest.raises(Conflict):
            second.worker.claim_home()

    monkeypatch.setattr(first.worker, "_drain", fake_drain)
    try:
        first.worker.drain(timeout_s=1)
        assert [w["worker_key"] for w in seen["live"]] == [first.worker.worker_key]
        # ...and it releases the home when the drain ends.
        assert first.store.live_workers(ttl_s=600, host=first.worker.host) == []
    finally:
        second.close()
        first.close()


# -- a run is not enqueued for another build --------------------------------


def test_run_start_refuses_a_foreign_build_worker(context, run_factory):
    _foreign_worker(context)
    run = run_factory(tasks=["write-greeting"], start=False)

    with pytest.raises(Conflict) as refused:
        context.runs.start(run.run_id)

    detail = str(refused.value)
    assert "owned by a different benchy build" in detail
    assert "shared-checkout@ffffffffffff" in detail
    # Nothing was enqueued: the run is still the draft the caller planned.
    assert context.store.get_run(run.run_id).status.value in {"PLANNED", "DRAFT"}


def test_handoff_refuses_before_it_creates_a_single_run(context, monkeypatch):
    _foreign_worker(context)

    def _must_not_run(**_kwargs):  # pragma: no cover - asserted by the refusal
        raise AssertionError("handoff cloned a source before refusing")

    monkeypatch.setattr(context.onboarding, "resolve_source", _must_not_run)
    with pytest.raises(Conflict) as refused:
        context.handoff().evaluate(
            repo_url="https://example.invalid/harness",
            model_refs=["fixture-model"],
        )
    assert "owned by a different benchy build" in str(refused.value)


def test_waiting_on_a_foreign_worker_refuses_instead_of_returning(tmp_path):
    """A worker of another build must never finalise the run we wait on."""
    settings = Settings.load(tmp_path / "home")
    settings.runtime = "simulated"
    context = AppContext.create(settings, runtime="simulated", start_worker=False)
    try:
        _foreign_worker(context)
        with pytest.raises(Conflict) as refused:
            demo._execution_owner(context, "run_waiting")
        assert "would be executed by a worker built from other code" in str(refused.value)
    finally:
        context.close()


# -- the bundle names both builds ------------------------------------------


def test_report_records_submitted_and_executed_build(context, run_factory):
    run = run_factory(tasks=["write-greeting"], start=False)
    summary = build_summary(
        context.store, context.settings, context.store.get_run(run.run_id)
    )

    build = summary["run"]["build"]
    assert build["submitted"]["pid"] == os.getpid()
    assert build["executed"]["pid"] == os.getpid()
    # Same process submitted and finalised: one build, provably.
    assert build["consistent"] is True
    # report.json's config block is what compare reads.
    assert summary["config"]["build"]["pid"] == os.getpid()
    assert summary["config"]["build"]["version"] == build_info.executing_identity()["version"]
    assert summary["config"]["build_consistent"] is True
    assert summary["integrity"]["build_consistent"] is True


def test_report_flags_a_run_finalised_by_another_build(context, run_factory):
    run = run_factory(tasks=["write-greeting"], start=False)
    stored = context.store.get_run(run.run_id)
    other = {
        **stored.recovery["build"]["submitted"],
        "commit": "e" * 40,
        "dirty": False,
        "checkout": "shared-checkout",
        "source": "git",
        "version": "0.0.0-old",
        "pid": 999999,
        "imported_at": 1.0,
    }
    mixed = replace(
        stored, recovery={**stored.recovery, "build": {"submitted": other}}
    )

    summary = build_summary(context.store, context.settings, mixed)

    assert summary["run"]["build"]["consistent"] is False
    assert summary["config"]["build_consistent"] is False
    assert summary["integrity"]["build_consistent"] is False


def test_a_legacy_run_without_a_build_stamp_is_unknown_not_consistent(
    context, run_factory
):
    run = run_factory(tasks=["write-greeting"], start=False)
    stored = context.store.get_run(run.run_id)
    legacy = replace(stored, recovery={"preflight_exclusions": []})

    summary = build_summary(context.store, context.settings, legacy)

    assert summary["run"]["build"]["submitted"] is None
    assert summary["run"]["build"]["consistent"] is None
    assert summary["integrity"]["build_consistent"] is None


# -- compare refuses across builds -----------------------------------------


def _bundle(root, name: str, *, commit: str, consistent=None, results=None):
    run = root / name
    run.mkdir(parents=True)
    report = {
        "schema_version": 1,
        "run_id": name,
        "run": {
            "build": {
                "submitted": {"commit": commit, "dirty": False},
                "executed": {"commit": commit, "dirty": False},
                "consistent": consistent,
            }
        },
        "config": {
            "harness": "h",
            "model": "m",
            "capabilities": {"max_steps": 40},
            "comparability_key": "k-same",
            "build": {"commit": commit, "dirty": False},
            "build_consistent": consistent,
        },
        "trials": results or [],
    }
    (run / "report.json").write_text(json.dumps(report), encoding="utf-8")
    return run


def test_compare_refuses_two_different_builds(tmp_path):
    a = _bundle(tmp_path, "a", commit="a" * 40)
    b = _bundle(tmp_path, "b", commit="b" * 40)

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "different benchy build" in comparison.not_comparable_reason
    assert "aaaaaaaaaaaa" in comparison.not_comparable_reason


def test_compare_refuses_a_bundle_that_mixed_two_builds(tmp_path):
    a = _bundle(tmp_path, "a", commit="a" * 40, consistent=False)
    b = _bundle(tmp_path, "b", commit="a" * 40)

    comparison = compare_runs(a, b)

    assert comparison.comparable is False
    assert "finalised by a different build" in comparison.not_comparable_reason


def test_compare_still_pairs_two_bundles_from_one_build(tmp_path):
    a = _bundle(tmp_path, "a", commit="a" * 40, consistent=True)
    b = _bundle(tmp_path, "b", commit="a" * 40, consistent=True)

    comparison = compare_runs(a, b)

    assert comparison.comparable is True


# -- one home per worker, and the nightly gate keeps its own -----------------
#
# `claim_home` refuses *any* second worker, which is right for the queue but
# broke the documented gate: `ops/prompts/qa-nightly.md` ran `benchy demo` on
# the default home, which the live service's worker owns, so every nightly fire
# would fail step 3. The gate now gives demo a home of its own; these tests pin
# both halves — the gate sequence stays green, and a demo that *does* target a
# busy home refuses instead of starting a second worker or reporting a false
# empty result.


def _demo_settings(home):
    settings = Settings.load(home)
    settings.runtime = "process"
    settings.sim_delay = 0.0
    settings.worker_poll_s = 0.02
    settings.lease_ttl_s = 5
    settings.heartbeat_s = 1
    settings.max_workers = 2
    settings.auto_worker = False
    return settings


def test_the_gate_demo_stays_green_while_a_worker_owns_the_default_home(tmp_path):
    """`benchy demo --home <fresh>` → `benchy verify <bundle>` is unaffected."""
    service = AppContext.create(
        _demo_settings(tmp_path / "service-home"), start_worker=True
    )
    gate = AppContext.create(_demo_settings(tmp_path / "gate-demo-home"), start_worker=True)
    try:
        run = demo.run_demo(gate, timeout_s=120)
        bundle = (run.recovery or {}).get("bundle") or {}

        assert run.status.value == "COMPLETED", run.recovery
        assert bundle.get("path"), run.recovery
        verified = gate.evidence.verify_bundle(bundle["path"])
        assert verified.ok, verified.errors
    finally:
        gate.close()
        service.close()


def test_a_demo_targeting_a_busy_home_fails_closed(settings):
    """No `--home`: the demo's local worker is refused, never doubled up."""
    owner = AppContext.create(settings, runtime="simulated", start_worker=True)
    try:
        with pytest.raises(Conflict) as refused:
            AppContext.create(settings, runtime="simulated", start_worker=True)
        detail = str(refused.value)
        assert "another benchy worker is executing this home" in detail
        assert str(os.getpid()) in detail
    finally:
        owner.close()


def test_the_nightly_gate_runs_the_demo_in_its_own_home():
    """The prompt and the one-worker guard cannot drift apart again."""
    prompt = (
        Path(__file__).resolve().parents[2] / "ops" / "prompts" / "qa-nightly.md"
    ).read_text(encoding="utf-8")
    demo_lines = [line for line in prompt.splitlines() if "benchy demo --" in line or ("benchy demo" in line and "bin/benchy demo" in line)]

    assert demo_lines, "qa-nightly.md no longer documents the demo gate"
    for line in demo_lines:
        assert "--home" in line, (
            "the demo gate must run in its own home: the default home is owned by "
            "the live service's worker and one home admits one worker (t_84f3c7ef)"
        )


def test_the_nightly_prompt_routes_every_wsl_command_through_exec():
    """A `wsl` line the default shell re-parses measures a tree it did not choose.

    `wsl bash -lc 'WT=… && cd "$WT"'` reaches bash with `$WT` already eaten by
    WSL's *default* shell: the step-2 pin aborted `rc=134` and every gate line
    exited `127` (`bash: line 1: -m: command not found`) on 2026-12-10
    (`t_7c11c3ce`). The prompt was fixed by hand to `wsl -e`; this test is what
    stops the next edit from putting `wsl bash -lc` back.
    """
    prompt = (
        Path(__file__).resolve().parents[2] / "ops" / "prompts" / "qa-nightly.md"
    ).read_text(encoding="utf-8")
    commanded = [
        line.strip() for line in prompt.splitlines() if line.strip().startswith("wsl ")
    ]
    assert commanded, "qa-nightly.md no longer routes any command through `wsl`"

    problems: list[str] = []

    # 1. Every `wsl` command line hands argv straight to bash.
    for line in commanded:
        if line.startswith("wsl -e bash -lc"):
            continue
        # Sole exception: `make` installs as root and that line names no variable.
        if line.startswith("wsl -u root bash -lc") and "apt-get" in line:
            continue
        problems.append(
            f"`{line}` runs a wsl command without `-e`: a variable assigned inside "
            "`wsl bash -lc '…'` is expanded by WSL's default shell and arrives "
            "empty; use `wsl -e bash -lc`"
        )

    # 2. The pin block prints exactly one line — the SHA.
    pin_lines = [line for line in commanded if "git worktree add" in line]
    assert pin_lines, "qa-nightly.md no longer pins a tree with `git worktree add`"
    for line in pin_lines:
        # Only the `add` clause is measured: `2>/dev/null` earlier on the same line
        # belongs to the sibling `git worktree remove`, and would satisfy a check on
        # the whole line while the add clause's own redirect went missing (round 1).
        tail = line[line.index("git worktree add") :]
        if "--quiet" not in tail:
            problems.append(
                f"`{line}` — the pin must pass `--quiet`: `git worktree add` writes "
                "`Preparing worktree …` / `HEAD is now at …` to stdout, so the PIN "
                "block returns prose instead of the SHA (`2>/dev/null` only drops "
                "the stderr progress)"
            )
        if "2>/dev/null" not in tail:
            problems.append(
                f"`{line}` — the pin must silence git's stderr with `2>/dev/null`: "
                "the `Updating files: N%` progress buries the one line that is the pin"
            )

    # 3. `pin12` is literal: the first 12 characters, never the first 7.
    pin12_at = prompt.find("pin12")
    assert pin12_at != -1, "qa-nightly.md no longer names `pin12`"
    if "first 12 characters" not in prompt[max(0, pin12_at - 400) : pin12_at + 400]:
        problems.append(
            "qa-nightly.md must define `pin12` as the first 12 characters next to "
            "its name (the name is literal — it once read \"first 7 as `pin12`\")"
        )

    assert not problems, "\n\n".join(problems)


def test_a_busy_home_is_a_refusal_not_an_empty_queue(settings):
    """`drain` must not turn "someone else owns this home" into "nothing to do"."""
    owner, other = _two_contexts(settings)
    try:
        owner.worker.start()
        with pytest.raises(Conflict) as refused:
            other.worker.drain(timeout_s=1)
        detail = str(refused.value)
        assert "another benchy worker is executing this home" in detail
        assert str(os.getpid()) in detail
    finally:
        owner.worker.stop()
        other.close()
        owner.close()


def test_planted_fails_closed_on_a_busy_home_instead_of_detected_false(settings):
    """The reported symptom: a busy home read as `detected=False` for every case."""
    owner, other = _two_contexts(settings)
    try:
        owner.worker.start()
        with pytest.raises(Conflict) as refused:
            run_planted_failure(other, "oom", timeout_s=10)
        assert "another benchy worker is executing this home" in str(refused.value)
    finally:
        owner.worker.stop()
        other.close()
        owner.close()
