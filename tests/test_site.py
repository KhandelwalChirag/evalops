"""Static dashboard: discovery, aggregation, pages, escaping, artifacts."""

from __future__ import annotations

import json

from evalops.adapters.fake import FakeAdapter
from evalops.core.models import RunConfig
from evalops.exec.fake import FakeProvider
from evalops.orchestrator.run import RunOrchestrator
from evalops.site import build_site, discover_runs
from evalops.tasks.demo import build_demo


def _run_demo(root):
    demo = build_demo(root / "demo")
    adapter = FakeAdapter(scripts=demo.scripts, flaky=demo.flaky)
    config = RunConfig(
        run_id="site-run",
        tasks=["write-hello", "fix-greeting", "tamper-attempt", "flaky-infra"],
        harness="fake",
        model="fake-model",
        provider="fake",
        trials_per_task=1,
        budget_usd=5.0,
    )
    RunOrchestrator(
        provider=FakeProvider(),
        adapter=adapter,
        secrets=demo.secrets,
        root_dir=root / "runs",
        config=config,
        tasks=demo.tasks,
        recipes=demo.recipes,
    ).execute()
    return demo


def test_site_builds_index_and_run_pages(tmp_path):
    _run_demo(tmp_path)
    out = build_site(tmp_path / "runs", tmp_path / "site")

    index = (out / "dashboard.html").read_text()
    assert "site-run" in index
    assert "aggregate score" in index
    assert "runs/site-run/index.html" in index

    run_page = (out / "runs" / "site-run" / "index.html").read_text()
    assert "Denominator integrity" in run_page
    assert "Automation audit" in run_page
    assert "write-hello" in run_page
    assert "tamper-attempt" in run_page
    assert "Integrity signals" in run_page
    assert "manifest digest" in run_page
    assert "Evidence artifacts" in run_page


def test_site_ships_the_landing_page_and_docs(tmp_path):
    """The front door is the landing page; the dashboard and docs sit behind it."""
    _run_demo(tmp_path)
    out = build_site(tmp_path / "runs", tmp_path / "site")

    landing = (out / "index.html").read_text()
    assert "<title>evalops" in landing
    assert "prefers-reduced-motion" in landing

    assert (out / "dashboard.html").exists()
    assert (out / "docs.html").exists()
    assert (out / "how-it-works.html").exists()
    architecture = (out / "how-it-works.html").read_text()
    assert "System architecture" in architecture
    assert "Agent sandbox" in architecture
    assert 'url("fonts/inter.woff2")' in architecture
    assert (out / "fonts" / "inter.woff2").exists()
    assert (out / "fonts" / "instrument-serif-italic.woff2").exists()

    docs = (out / "docs.html").read_text()
    assert "Trust guarantees" in docs
    assert "<table>" in docs

    # the dashboard links back to the landing and the docs
    dashboard = (out / "dashboard.html").read_text()
    assert "href='index.html'" in dashboard
    assert "href='docs.html'" in dashboard


def test_site_renders_events_and_artifacts(tmp_path):
    _run_demo(tmp_path)
    out = build_site(tmp_path / "runs", tmp_path / "site")
    run_out = out / "runs" / "site-run"

    events = (run_out / "events.html").read_text()
    assert "trial.state" in events
    assert "supervisor.episode" in events or "integrity.tamper" in events

    artifact_pages = list(run_out.glob("artifact-*.html"))
    assert artifact_pages, "evidence artifact pages should be generated"
    combined = "\n".join(p.read_text() for p in artifact_pages)
    assert "fsdiff" in combined or "solution.txt" in combined

    assert (run_out / "manifest.json").exists()
    assert (run_out / "report.md").exists()


def test_site_json_index(tmp_path):
    _run_demo(tmp_path)
    out = build_site(tmp_path / "runs", tmp_path / "site")
    data = json.loads((out / "site.json").read_text())
    assert data["runs"][0]["run_id"] == "site-run"
    assert data["runs"][0]["bundle_ok"] is True
    assert data["runs"][0]["trials"] == 4


def test_site_escapes_untrusted_strings(tmp_path):
    run_dir = tmp_path / "runs" / "evil-run"
    run_dir.mkdir(parents=True)
    report = {
        "run_id": "evil-run",
        "summary": {
            "attempted": 1, "scored": 1, "passed": 0, "failed": 1, "excluded": 0,
            "pass_rate": 0.0, "excluded_by_class": {}, "cost_usd": 0.0, "duration_s": 0.0,
            "per_task": {"<script>alert(1)</script>": {"attempted": 1, "scored": 1, "passed": 0, "failed": 1, "excluded": 0}},
        },
        "audit": {"trials": 1, "semantic_mutations": 0, "tamper_events": 0, "tamper_paths": []},
        "manifest_digest": "x",
        "env_hashes": [],
        "bundle_ok": True,
        "bundle_errors": [],
        "results": [
            {
                "task_id": "<script>alert(1)</script>", "trial_index": 0, "state": "VERDICT",
                "verdict": "FAIL", "failure_class": "MODEL_FAIL", "attempts": 1,
                "excluded": False, "exclude_reason": "<img src=x onerror=alert(1)>",
                "cost_usd": 0.0, "duration_s": 0.0, "evidence": {},
            }
        ],
    }
    (run_dir / "report.json").write_text(json.dumps(report))
    (run_dir / "events.jsonl").write_text(
        json.dumps({"seq": 1, "ts": 0, "run_id": "evil-run", "kind": "<script>x</script>", "trial_id": None, "data": {}}) + "\n"
    )

    out = build_site(tmp_path / "runs", tmp_path / "site")
    index = (out / "dashboard.html").read_text()
    run_page = (out / "runs" / "evil-run" / "index.html").read_text()
    events_page = (out / "runs" / "evil-run" / "events.html").read_text()

    for page in (index, run_page, events_page):
        assert "<script>alert(1)</script>" not in page
        assert "<img src=x onerror=alert(1)>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in run_page
    assert "&lt;script&gt;x&lt;/script&gt;" in events_page


def test_models_page_pairs_models_and_keeps_exclusions_out_of_the_score(tmp_path):
    """A leaderboard: same tasks, different models, exclusions shown not scored."""
    def _run(run_id, model, results):
        d = tmp_path / "runs" / run_id
        d.mkdir(parents=True)
        (d / "report.json").write_text(json.dumps({
            "run_id": run_id,
            "config": {"model": model, "harness": "mini-swe-agent",
                        "harness_config": {"suite": "sweep"}},
            "summary": {"passed": 0, "scored": 0, "excluded": 0, "cost_usd": 0.0},
            "results": results,
        }))
        (d / "events.jsonl").write_text("")

    def _result(task_id, verdict, excluded=False, reason=""):
        return {"task_id": task_id, "verdict": None if excluded else verdict,
                "excluded": excluded, "exclude_reason": reason}

    _run("a", "model-a", [_result("t1", "PASS"), _result("t2", "FAIL")])
    _run("b", "model-b", [_result("t1", "PASS"), _result("t2", None, True, "INFRA_MODEL: rate limited")])

    out = build_site(tmp_path / "runs", tmp_path / "site")
    page = (out / "models.html").read_text()

    assert "model-a" in page and "model-b" in page
    assert "sweep" in page
    # the excluded task is visible, and is not counted as a loss for model-b
    assert "EXCLUDED" in page
    assert "<span>1/1</span>" in page  # model-b: one scored pass, one excluded
    assert "<span>1/2</span>" in page  # model-a: one pass, one fail
    assert "data-bar" in page


def test_site_has_live_controls_and_visual_state(tmp_path):
    """The generated pages have working filters, bars, and a score ring."""
    _run_demo(tmp_path)
    out = build_site(tmp_path / "runs", tmp_path / "site")

    dashboard = (out / "dashboard.html").read_text()
    assert "id='runsTable'" in dashboard
    assert "data-filter='#runsTable tbody tr'" in dashboard
    assert "Score trend" in dashboard
    assert "class='kpi'" in dashboard
    assert "data-bar=" in dashboard
    assert "Denominator integrity" in dashboard

    run_page = (out / "runs" / "site-run" / "index.html").read_text()
    assert 'class="ring"' in run_page
    assert "summary-grid" in run_page
    assert "data-copy=" in run_page

    events = (out / "runs" / "site-run" / "events.html").read_text()
    assert "id='eventsTable'" in events
    assert 'data-filter="#eventsTable tbody tr"' in events
    assert "Event log" in events

    models = (out / "models.html").read_text()
    assert "id='models-0'" in models
    assert "passed/scored" in models
    assert "data-bar" in models


def test_discover_runs_skips_incomplete_dirs(tmp_path):
    runs = tmp_path / "runs"
    (runs / "complete").mkdir(parents=True)
    (runs / "complete" / "report.json").write_text(json.dumps({"run_id": "complete"}))
    (runs / "incomplete").mkdir()
    (runs / "not-a-run.txt").write_text("x")
    found = discover_runs(runs)
    assert [r.run_id for r in found] == ["complete"]
