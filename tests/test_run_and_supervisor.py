"""Run orchestration + supervision: retries, exclusions, quarantine, audit."""

from __future__ import annotations

import threading

import pytest

from evalops.adapters.fake import FakeAdapter
from evalops.core.evidence import verify_bundle
from evalops.core.models import FailureClass, RunConfig, TrialResult, TrialState, Verdict
from evalops.exec.fake import FakeProvider
from evalops.orchestrator.run import RunOrchestrator
from evalops.supervisor.actions import Action, ActionType, PROPOSAL_ONLY, validate
from evalops.supervisor.digest import build_digest
from evalops.supervisor.sentinel import Sentinel, SentinelConfig
from evalops.tasks.demo import build_demo


def _run(tmp_path, demo, adapter, *, run_id="t1", tasks=None, trials=1, retries=2, budget=5.0, secrets=None, workers=1):
    config = RunConfig(
        run_id=run_id,
        tasks=tasks if tasks is not None else list(demo.tasks),
        harness="fake",
        model="fake-model",
        provider="fake",
        trials_per_task=trials,
        max_infra_retries=retries,
        budget_usd=budget,
        max_workers=workers,
    )
    orchestrator = RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=secrets or demo.secrets,
        root_dir=tmp_path / "runs",
        config=config,
        tasks=demo.tasks,
        recipes=demo.recipes,
    )
    return orchestrator.execute()


# ------------------------------------------------------------------- happy path


def test_happy_path_passes_and_bundles(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, flaky=demo.flaky)
    result = _run(tmp_path, demo, adapter, tasks=["write-hello", "fix-greeting"])

    assert result.summary["passed"] == 2
    assert result.summary["scored"] == 2
    assert result.summary["excluded"] == 0
    assert result.bundle_ok, result.bundle_errors

    ok, errors, _ = verify_bundle(result.bundle_dir)
    assert ok, errors

    from pathlib import Path

    report = Path(result.report_md).read_text(encoding="utf-8")
    assert "denominator integrity" in report
    assert result.manifest_digest[:8] in report


def test_tamper_forensics_surface_in_audit(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, flaky=demo.flaky)
    result = _run(tmp_path, demo, adapter, tasks=["tamper-attempt"])

    trial = result.results[0]
    assert trial.verdict == Verdict.FAIL  # isolation held
    assert "tamper" in trial.evidence
    assert result.audit["tamper_events"] == 1
    assert "test_solution.py" in result.audit["tamper_paths"]
    assert result.audit["semantic_mutations"] == 0


def test_retry_is_bounded_and_disclosed(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, flaky=demo.flaky)
    result = _run(tmp_path, demo, adapter, tasks=["flaky-infra"])

    trial = result.results[0]
    assert trial.verdict == Verdict.PASS
    assert trial.attempts == 2
    assert result.audit["infra_retry_attempts"] == 1
    assert result.audit["trials_with_retries"] == 1
    assert result.audit["trials_retried_then_completed"] == 1


# ------------------------------------------------------------------ exclusions


def test_task_failing_every_attempt_is_excluded_not_scored(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, fail_tasks={"write-hello"})
    result = _run(tmp_path, demo, adapter, tasks=["write-hello"], retries=0)

    trial = result.results[0]
    assert trial.excluded
    assert not trial.verdict
    assert result.summary["scored"] == 0
    assert result.summary["excluded"] == 1
    assert result.audit["excluded_by_class"] == {"HARNESS_CRASH": 1}
    # the exclusion is visible with a reason in the report
    from pathlib import Path

    report = Path(result.report_md).read_text(encoding="utf-8")
    assert "HARNESS_CRASH" in report


def test_quarantine_after_repeated_infra_failures(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, fail_tasks={"write-hello"})
    result = _run(tmp_path, demo, adapter, tasks=["write-hello"], trials=3, retries=0)

    quarantined = [r for r in result.results if "quarantined" in r.exclude_reason]
    assert quarantined, [r.to_dict() for r in result.results]
    assert result.audit["quarantined_tasks"] == ["write-hello"]


def test_budget_kill_excludes_remaining_trials(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts)
    result = _run(tmp_path, demo, adapter, tasks=["write-hello", "fix-greeting"], budget=0.0)

    assert result.summary["excluded"] == 2
    assert result.audit["budget_kills"] == 1
    assert all(r.excluded for r in result.results)


def test_missing_gold_prevents_trial(tmp_path):
    from evalops.core.secretstore import SecretStore

    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts)
    empty_secrets = SecretStore(tmp_path / "runs" / "no-gold-secrets")
    with pytest.raises(KeyError):
        _run(tmp_path, demo, adapter, tasks=["write-hello"], run_id="needs-gold", secrets=empty_secrets)


def test_duplicate_run_id_refused(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts)
    _run(tmp_path, demo, adapter, tasks=["write-hello"], run_id="same")
    with pytest.raises(ValueError, match="already exists"):
        _run(tmp_path, demo, adapter, tasks=["write-hello"], run_id="same")


# ------------------------------------------------------------------ supervisor


def _result(task_id, *, excluded=False, fclass=FailureClass.NONE, verdict=None, cost=0.0):
    return TrialResult(
        task_id=task_id,
        trial_index=0,
        state=TrialState.DEAD if excluded else TrialState.VERDICT,
        verdict=verdict,
        failure_class=fclass,
        excluded=excluded,
        exclude_reason=f"{fclass.value}: boom" if excluded else "",
        cost_usd=cost,
    )


def test_sentinel_budget_kill():
    digest = build_digest(run_id="r", results=[_result("a", cost=6.0)], budget=5.0, trials_total=10)
    actions = Sentinel().evaluate(digest)
    assert any(a.type == ActionType.KILL for a in actions)


def test_sentinel_escalates_recurring_infra_cluster():
    results = [
        _result(f"task-{i}", excluded=True, fclass=FailureClass.INFRA_ENV) for i in range(3)
    ]
    digest = build_digest(run_id="r", results=results, budget=5.0, trials_total=10)
    actions = Sentinel().evaluate(digest)
    assert any(a.type == ActionType.ESCALATE for a in actions)


def test_sentinel_quarantines_repeated_task_failures():
    results = [
        _result("flaky-task", excluded=True, fclass=FailureClass.INFRA_ENV),
        _result("flaky-task", excluded=True, fclass=FailureClass.INFRA_ENV),
    ]
    digest = build_digest(run_id="r", results=results, budget=5.0, trials_total=10)
    actions = Sentinel().evaluate(digest)
    quarantine = [a for a in actions if a.type == ActionType.QUARANTINE_TASK]
    assert quarantine and quarantine[0].task_id == "flaky-task"


def test_digest_detects_all_fail_suspect_task():
    results = [_result("sus", verdict=Verdict.FAIL) for _ in range(5)]
    digest = build_digest(run_id="r", results=results, budget=5.0, trials_total=10)
    assert any("suspect task" in a for a in digest.anomalies)


def test_capability_lattice_has_no_mutation_verbs():
    verbs = {a.value for a in ActionType}
    forbidden = {"EDIT_TEST", "EDIT_VERIFIER", "EDIT_TASK", "RETRY_UNTIL_PASS", "SHELL"}
    assert not (verbs & forbidden)
    assert ActionType.PROPOSE_RECIPE_PATCH in PROPOSAL_ONLY


def test_action_validation_requires_reason():
    with pytest.raises(ValueError):
        validate(Action(ActionType.ESCALATE, reason=""))
    validate(Action(ActionType.ESCALATE, reason="ok"))


def test_gateway_transcript_is_a_bundle_artifact(tmp_path):
    """Cost without receipts is not auditable: the transcript must be an artifact."""
    from evalops.core.evidence import ArtifactStore, RunManifest
    from evalops.gateway.base import GatewayRecorder
    from evalops.orchestrator.trial import record_gateway_log

    store = ArtifactStore(tmp_path / "store")
    manifest = RunManifest("run-1", {})
    log = tmp_path / "gateway.jsonl"
    GatewayRecorder(log).record(
        run_id="run-1", trial_id="t1", model="fake-model", prompt_tokens=1000, completion_tokens=500
    )

    evidence: dict[str, str] = {}
    cost = record_gateway_log(store, manifest, evidence, log, "t1")

    assert cost == pytest.approx(0.002)
    assert "gateway_log" in evidence
    assert any(a.sha256 == evidence["gateway_log"] for a in manifest.artifacts)
    # The transcript is retrievable from the store by its hash.
    assert "fake-model" in store.get_bytes(evidence["gateway_log"]).decode()


def test_missing_gateway_log_is_free_and_quiet(tmp_path):
    from evalops.core.evidence import ArtifactStore, RunManifest
    from evalops.orchestrator.trial import record_gateway_log

    evidence: dict[str, str] = {}
    cost = record_gateway_log(ArtifactStore(tmp_path), RunManifest("r", {}), evidence, None, "t1")
    assert cost == 0.0
    assert evidence == {}


# ------------------------------------------------------- local multi-node


class _RendezvousAdapter(FakeAdapter):
    """Blocks every worker inside its own task until all of them have arrived.

    Overlap is proven by a barrier the workers must reach from inside
    ``run()``, not by measuring wall-clock: a serial scheduler can never
    release it, however fast or slow the host is, so the probe cannot be
    fooled by CI load. The barrier times out only when a party is missing.
    """

    def __init__(self, parties: int, *, timeout: float = 30.0, **kwargs):
        super().__init__(**kwargs)
        self.barrier = threading.Barrier(parties, timeout=timeout)
        self._lock = threading.Lock()
        self._inside = 0
        self._seen: set[str] = set()
        self.max_concurrent = 0
        self.rendezvoused = False

    def run(self, sandbox, task, *, model, model_base_url, api_key="", timeout=900):
        first_visit = False
        with self._lock:
            self._inside += 1
            self.max_concurrent = max(self.max_concurrent, self._inside)
            if task.task_id not in self._seen:
                self._seen.add(task.task_id)
                first_visit = True
        try:
            # Only the first attempt of a trial joins the barrier, so an
            # infra retry can never consume a second slot and deadlock it.
            if first_visit:
                self.barrier.wait()
                self.rendezvoused = True
        except threading.BrokenBarrierError:
            # A missing worker: the barrier is broken and overlap is disproved.
            pass
        finally:
            with self._lock:
                self._inside -= 1
        return super().run(
            sandbox, task, model=model, model_base_url=model_base_url, api_key=api_key, timeout=timeout
        )


def test_parallel_workers_keep_results_ordered_and_auditable(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts)
    tasks = ["write-hello", "fix-greeting", "tamper-attempt"]

    result = _run(tmp_path, demo, adapter, tasks=tasks, workers=3)

    assert [r.task_id for r in result.results] == tasks
    assert result.summary["scored"] == 3
    assert result.bundle_ok, result.bundle_errors

    # The event log is the source of truth: sequence numbers stay unique and
    # contiguous even when several workers write concurrently.
    import json
    from pathlib import Path

    seqs = [
        json.loads(line)["seq"]
        for line in Path(result.run_dir, "events.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(seqs) == len(set(seqs))
    assert sorted(seqs) == list(range(1, len(seqs) + 1))


def test_parallel_workers_actually_overlap(tmp_path):
    demo = build_demo(tmp_path / "demo")
    tasks = ["write-hello", "fix-greeting"]
    adapter = _RendezvousAdapter(parties=len(tasks), scripts=demo.scripts)

    result = _run(tmp_path, demo, adapter, tasks=tasks, workers=len(tasks))

    # Both workers must be inside their task at the same time. The barrier is
    # the durable signal: it only releases once every expected worker reaches
    # it, so this assertion is independent of how loaded the machine is.
    assert adapter.rendezvoused, "workers did not run inside their task simultaneously"
    assert adapter.max_concurrent == len(tasks), adapter.max_concurrent
    assert result.summary["scored"] == len(tasks)


def test_overlap_probe_rejects_serial_execution(tmp_path):
    """Negative control: at concurrency 1 the probe must never report overlap."""
    demo = build_demo(tmp_path / "demo")
    tasks = ["write-hello", "fix-greeting"]
    adapter = _RendezvousAdapter(parties=len(tasks), timeout=2.0, scripts=demo.scripts)

    _run(tmp_path, demo, adapter, tasks=tasks, workers=1)

    assert not adapter.rendezvoused
    assert adapter.max_concurrent == 1


def test_parallel_mode_keeps_exclusions_visible(tmp_path):
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, fail_tasks={"write-hello"})

    result = _run(tmp_path, demo, adapter, tasks=["write-hello", "fix-greeting"], workers=2)

    assert result.summary["excluded"] == 1
    assert result.summary["scored"] == 1
    assert result.bundle_ok


def test_a_task_bigger_than_the_node_is_excluded_not_under_provisioned(tmp_path):
    """The local node is the measurement environment; a fat task must not run short."""
    demo = build_demo(tmp_path / "demo")
    adapter = FakeAdapter(scripts=demo.scripts)
    demo.recipes["write-hello"].resources = {"cpus": 10_000, "memory_mb": 10_000_000}

    result = _run(tmp_path, demo, adapter, tasks=["write-hello", "fix-greeting"], workers=2)

    excluded = [r for r in result.results if r.task_id == "write-hello"]
    assert excluded and excluded[0].excluded
    assert "local node provides" in excluded[0].exclude_reason
    assert result.summary["scored"] == 1  # the other task still ran


# ------------------------------------------------------- credential boundary


class _KeyCapturingAdapter(FakeAdapter):
    """Records exactly what the orchestration layer hands the harness."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.seen: list[dict] = []

    def run(self, sandbox, task, *, model, model_base_url, api_key="", timeout=900):
        self.seen.append({"api_key": api_key, "model_base_url": model_base_url})
        return super().run(
            sandbox, task, model=model, model_base_url=model_base_url, api_key=api_key, timeout=timeout
        )


def test_real_api_key_never_reaches_the_sandbox(tmp_path):
    """The gateway holds the upstream credential; the agent sees a placeholder.

    A harness exports its key into a shell env, so passing the real one through
    would hand every agent `env` a working credential.
    """
    import json

    demo = build_demo(tmp_path / "demo")
    adapter = _KeyCapturingAdapter(scripts=demo.scripts)
    config = RunConfig(
        run_id="creds",
        tasks=["write-hello"],
        harness="fake",
        model="fake-model",
        provider="fake",
        trials_per_task=1,
        max_infra_retries=0,
        budget_usd=5.0,
    )
    orchestrator = RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=demo.secrets,
        root_dir=tmp_path / "runs",
        config=config,
        tasks=demo.tasks,
        recipes=demo.recipes,
        gateway_upstream="http://127.0.0.1:9",  # never contacted by the fake adapter
        gateway_api_key="sk-real-upstream",
    )
    orchestrator.execute()

    assert len(adapter.seen) == 1
    seen = adapter.seen[0]
    assert seen["api_key"] == "evalops-gateway"
    assert "sk-real-upstream" not in json.dumps(seen)
    assert seen["model_base_url"].startswith("http://127.0.0.1:"), "harness must be pointed at the gateway"


# --------------------------------------------------------------- report cost truth


def _cost_result(*, cost: float = 0.0) -> TrialResult:
    return TrialResult(
        task_id="unknown-price-task",
        trial_index=0,
        state=TrialState.VERDICT,
        verdict=Verdict.PASS,
        cost_usd=cost,
    )


def _audit() -> dict:
    return {
        "trials": 1, "infra_retry_attempts": 0, "trials_with_retries": 0,
        "trials_retried_then_completed": 0, "resumed_trials": 0,
        "quarantined_tasks": [], "escalations": 0, "budget_kills": 0,
        "tamper_events": 0, "tamper_paths": [], "semantic_mutations": 0,
        "excluded_trials": 0, "excluded_by_class": {},
        "agent_spend_usd": 0.0, "human_interventions": 0,
    }


def test_summary_and_report_render_unknown_price_as_unknown_not_zero():
    from evalops.core.models import RunConfig
    from evalops.report.report import build_summary, render_report_html, render_report_markdown

    results = [_cost_result()]
    summary = build_summary(results, unknown_price_calls=3)
    assert summary["price_known"] is False
    assert summary["unknown_price_calls"] == 3

    config = RunConfig(run_id="r-cost", tasks=["unknown-price-task"], harness="fake", model="mystery-model")
    markdown = render_report_markdown(
        run_id="r-cost",
        config=config,
        summary=summary,
        results=results,
        audit=_audit(),
        manifest_digest="abc123",
        env_hashes=[],
        bundle_ok=True,
        bundle_errors=[],
    )
    assert "agent spend **unknown**" in markdown
    assert "3 unknown-price calls" in markdown
    assert "not $0.0000" in markdown
    assert "agent spend:                   unknown (3 unknown-price calls" in markdown

    html = render_report_html(
        run_id="r-cost",
        config=config,
        summary=summary,
        results=results,
        audit=_audit(),
        manifest_digest="abc123",
        env_hashes=[],
        bundle_ok=True,
        bundle_errors=[],
    )
    assert "unknown" in html
    assert "3 unknown-price calls" in html


def test_write_report_reads_unknown_price_truth_from_bundled_transcript(tmp_path):
    import hashlib
    import json
    from pathlib import Path

    from evalops.gateway.pricing import estimate_cost
    from evalops.report.report import build_summary, write_report

    # A fake model absent from the price table: zero cost, unknown price.
    calls = []
    for prompt_tokens, completion_tokens in ((10, 5), (20, 10)):
        cost, known = estimate_cost("mystery-model-unpriced", prompt_tokens, completion_tokens)
        assert known is False
        calls.append(
            json.dumps(
                {
                    "model": "mystery-model-unpriced",
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "cost_usd": cost,
                    "price_known": known,
                }
            )
        )
    records = "\n".join(calls) + "\n"
    digest = hashlib.sha256(records.encode("utf-8")).hexdigest()
    run_dir = tmp_path / "run"
    artifacts = run_dir / "bundle" / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / digest).write_text(records, encoding="utf-8")

    result = _cost_result()
    result.evidence["gateway_log"] = digest
    summary = build_summary([result])
    assert summary["price_known"] is True  # only the report can see the receipt

    report_md, report_json, _ = write_report(
        run_dir,
        run_id="r-cost",
        config=RunConfig(run_id="r-cost", tasks=["unknown-price-task"], harness="fake", model="fake-unknown"),
        summary=summary,
        results=[result],
        audit=_audit(),
        manifest_digest="abc123",
        env_hashes=[],
        bundle_ok=True,
        bundle_errors=[],
    )

    payload = json.loads(Path(report_json).read_text())
    assert payload["summary"]["price_known"] is False
    assert payload["summary"]["unknown_price_calls"] == 2
    text = Path(report_md).read_text()
    assert "agent spend **unknown**" in text
    assert "2 unknown-price calls" in text
    cost_section = text.split("## Cost")[1].split("##")[0]
    assert "agent spend **$0.0000**" not in cost_section
    assert "not $0.0000" in cost_section


def test_gateway_receipt_records_unknown_price_truth(tmp_path):
    from evalops.core.evidence import ArtifactStore, RunManifest
    from evalops.gateway.base import GatewayRecorder
    from evalops.orchestrator.trial import record_gateway_log

    store = ArtifactStore(tmp_path / "store")
    manifest = RunManifest("run-1", {})
    log = tmp_path / "gateway.jsonl"
    GatewayRecorder(log).record(
        run_id="run-1",
        trial_id="t1",
        model="mystery-model-unpriced",
        prompt_tokens=1000,
        completion_tokens=500,
    )
    evidence: dict[str, str] = {}

    cost = record_gateway_log(store, manifest, evidence, log, "t1")

    assert cost == 0.0
    assert evidence["gateway_calls"] == "1"
    assert evidence["unknown_price_calls"] == "1"
    assert evidence["price_known"] == "0"
    assert "gateway_log" in evidence


def test_summary_audit_and_cli_use_trial_price_truth(tmp_path, capsys):
    from evalops.cli import _trial_progress
    from evalops.core.events import EventLog
    from evalops.report.audit import build_automation_audit, render_automation_audit
    from evalops.report.report import build_summary

    result = _cost_result()
    result.evidence.update(
        {"unknown_price_calls": "2", "price_known": "0", "gateway_calls": "2"}
    )

    summary = build_summary([result])
    assert summary["price_known"] is False
    assert summary["unknown_price_calls"] == 2

    audit = build_automation_audit(EventLog(tmp_path / "events.jsonl"), [result])
    assert audit["price_known"] is False
    assert audit["unknown_price_calls"] == 2
    audit_text = render_automation_audit(audit)
    assert "agent spend:                   unknown (2 unknown-price calls)" in audit_text
    assert "agent spend:                   $0.0000" not in audit_text

    _trial_progress("unknown-price-task", 0, result)
    progress = capsys.readouterr().out
    assert "unknown (2 unknown-price calls)" in progress
    assert "$0.0000" not in progress


def test_manifest_summary_keeps_unknown_price_truth(tmp_path):
    import json
    import threading
    import urllib.request
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path

    class _Upstream(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            return

        def do_POST(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            payload = json.dumps(
                {
                    "choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1000, "completion_tokens": 500},
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Upstream)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    class _GatewayCallingAdapter(FakeAdapter):
        def run(self, sandbox, task, *, model, model_base_url, api_key="", timeout=900):
            request = urllib.request.Request(
                model_base_url.rstrip("/") + "/chat/completions",
                data=json.dumps({"model": model, "messages": []}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                response.read()
            return super().run(
                sandbox,
                task,
                model=model,
                model_base_url=model_base_url,
                api_key=api_key,
                timeout=timeout,
            )

    demo = build_demo(tmp_path / "demo")
    adapter = _GatewayCallingAdapter(scripts=demo.scripts)
    config = RunConfig(
        run_id="cost-truth",
        tasks=["write-hello"],
        harness="fake",
        model="mystery-model-unpriced",
        provider="fake",
        trials_per_task=1,
        budget_usd=5.0,
    )
    try:
        result = RunOrchestrator(
            provider=FakeProvider(),
            adapter=adapter,
            secrets=demo.secrets,
            root_dir=tmp_path / "runs",
            config=config,
            tasks=demo.tasks,
            recipes=demo.recipes,
            gateway_upstream=f"http://127.0.0.1:{server.server_address[1]}",
        ).execute()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    trial = result.results[0]
    assert trial.evidence["unknown_price_calls"] == "1"
    assert trial.evidence["price_known"] == "0"
    assert result.summary["price_known"] is False
    assert result.summary["unknown_price_calls"] == 1

    manifest = json.loads((Path(result.run_dir) / "manifest.json").read_text())
    assert manifest["extra"]["summary"]["price_known"] is False
    assert manifest["extra"]["summary"]["unknown_price_calls"] == 1
    assert manifest["extra"]["audit"]["unknown_price_calls"] == 1
    report = json.loads(Path(result.report_json).read_text())
    assert report["summary"]["price_known"] is False
    assert report["summary"]["unknown_price_calls"] == 1
    markdown = Path(result.report_md).read_text()
    assert "agent spend **unknown**" in markdown
    assert "1 unknown-price call" in markdown
