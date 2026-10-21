"""Static dashboard for evalops runs — zero dependencies.

`evalops site` turns a runs directory into a self-contained website:

    site/
      index.html                  # aggregate dashboard + run table
      style.css
      site.json                   # machine-readable index
      runs/<run_id>/index.html    # score, trials, audit, evidence
      runs/<run_id>/events.html   # full event log, rendered
      runs/<run_id>/artifact-*.html
      runs/<run_id>/raw/<sha>     # downloadable text/binary artifacts
      runs/<run_id>/report.md
      runs/<run_id>/manifest.json

`evalops serve` builds the site and serves it locally for viewing.

Everything is escaped; no JavaScript beyond a local run filter; no network.
"""

from __future__ import annotations

import html
import json
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from evalops.core.hashing import sha256_file
from evalops.report.compare import load_test_results

STYLE = """
:root { color-scheme: dark; }
* { box-sizing: border-box; }
body { margin:0; background:#0b0e14; color:#d7dce5;
       font:14px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; }
main { max-width:1180px; margin:0 auto; padding:34px 22px 80px; }
a { color:#9ecbff; text-decoration:none; }
a:hover { text-decoration:underline; }
h1 { font-size:22px; margin:0 0 4px; color:#fff; }
h2 { font-size:13px; text-transform:uppercase; letter-spacing:.09em;
     color:#8b96a8; margin:30px 0 10px; }
.sub { color:#8b96a8; margin-bottom:22px; }
.cards { display:grid; grid-template-columns:repeat(auto-fit,minmax(145px,1fr)); gap:10px; }
.card { background:#121722; border:1px solid #1f2735; border-radius:10px; padding:13px 15px; }
.card .k { color:#8b96a8; font-size:11px; text-transform:uppercase; letter-spacing:.06em; }
.card .v { font-size:22px; color:#fff; margin-top:3px; }
table { width:100%; border-collapse:collapse; background:#121722;
        border:1px solid #1f2735; border-radius:10px; overflow:hidden; }
th,td { padding:8px 11px; text-align:right; border-bottom:1px solid #1b222e; vertical-align:top; }
th:first-child, td:first-child { text-align:left; }
th { color:#8b96a8; font-size:11px; text-transform:uppercase; letter-spacing:.05em; }
tr:last-child td { border-bottom:none; }
.pass,.ok { color:#63e6a4; } .fail,.bad { color:#ff8a93; } .muted { color:#67707f; }
.badge { display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; border:1px solid; }
.badge.ok { background:#0f2e1c; border-color:#1f6b43; }
.badge.bad { background:#331416; border-color:#7a2630; }
.badge.info { background:#122033; border-color:#28456b; color:#9ecbff; }
pre { background:#0f131c; border:1px solid #1f2735; border-radius:10px;
      padding:13px; overflow:auto; font-size:12.5px; white-space:pre-wrap; }
ul { padding-left:20px; }
.warn { border-left:3px solid #b7791f; padding-left:14px; margin-top:26px; }
input { background:#121722; border:1px solid #2a3444; color:#d7dce5;
        border-radius:8px; padding:8px 11px; width:min(420px,100%); font:inherit; }
.foot { margin-top:44px; color:#67707f; font-size:11.5px; }
code { color:#9ecbff; }
.row { display:flex; gap:14px; flex-wrap:wrap; align-items:center; }
.topnav { display:flex; gap:16px; align-items:center; padding:14px 22px 0;
          max-width:1180px; margin:0 auto; font-size:12.5px; letter-spacing:-.01em; }
.topnav a { color:#8b96a8; }
.topnav a:hover { color:#d7dce5; text-decoration:none; }
.topnav .brand { color:#fff; font-weight:600; letter-spacing:-.02em; }
.topnav .brand::before { content:""; display:inline-block; width:6px; height:6px;
          border-radius:50%; background:#9ecbff; margin-right:7px; vertical-align:1px; }
.docs { max-width:1180px; margin:0 auto; padding:34px 22px 80px; }
.docs h1 { font-size:26px; margin:0 0 10px; }
.docs h2 { margin-top:34px; }
.docs table { margin:14px 0 22px; }
.docs blockquote { border-left:3px solid #2a3444; padding-left:14px; margin:16px 0; color:#aeb7c6; }
.docs pre code { font-size:12.5px; }
.toc { display:flex; flex-wrap:wrap; gap:8px 16px; margin:0 0 26px; font-size:12.5px; }
.toc a { color:#9ecbff; }
"""


# --------------------------------------------------------------------- helpers


def _e(value: Any) -> str:
    return html.escape(str(value), quote=True)


def _page(
    title: str,
    body: str,
    css_href: str,
    *,
    home_href: str = "index.html",
    dash_href: str = "dashboard.html",
) -> str:
    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='theme-color' content='#000000'>"
        f"<title>{_e(title)}</title><link rel='stylesheet' href='{css_href}'></head>"
        "<body>"
        f"<nav class='topnav'><a class='brand' href='{_e(home_href)}'>evalops</a>"
        f"<a href='{_e(dash_href)}'>runs</a>"
        "<a href='models.html'>models</a>"
        "<a href='docs.html'>docs</a></nav>"
        f"<main>{body}</main></body></html>"
    )


def _cards(items: list[tuple[str, Any]]) -> str:
    cells = "".join(
        f"<div class='card'><div class='k'>{_e(k)}</div><div class='v'>{_e(v)}</div></div>"
        for k, v in items
    )
    return f"<div class='cards'>{cells}</div>"


def _table(headers: list[str], rows: list[list[str]], *, empty: str = "none") -> str:
    if not rows:
        return f"<p class='muted'>{_e(empty)}</p>"
    head = "".join(f"<th>{_e(h)}</th>" for h in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _short(sha: str, n: int = 12) -> str:
    return f"{sha[:n]}…" if sha and len(sha) > n else (sha or "")


def _fmt_ts(ts: float) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(float(ts)))
    except (TypeError, ValueError):
        return "unknown"


@dataclass
class RunView:
    run_id: str
    directory: Path
    report: dict[str, Any]
    manifest: Optional[dict[str, Any]] = None
    summary: dict[str, Any] = field(default_factory=dict)
    audit: dict[str, Any] = field(default_factory=dict)
    config: dict[str, Any] = field(default_factory=dict)
    results: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    created_at: float = 0.0

    @property
    def bundle_dir(self) -> Path:
        return self.directory / "bundle"

    @property
    def pass_rate_text(self) -> str:
        rate = self.summary.get("pass_rate")
        return f"{rate:.1%}" if rate is not None else "n/a"

    @property
    def bundle_ok(self) -> bool:
        return bool(self.report.get("bundle_ok"))

    def blob_path(self, sha: str) -> Optional[Path]:
        candidates = [
            self.bundle_dir / "artifacts" / sha,
            self.directory / "evidence" / "blobs" / sha[:2] / sha,
        ]
        for candidate in candidates:
            if candidate.exists():
                return candidate
        return None


def _load_run(directory: Path) -> Optional[RunView]:
    report_path = directory / "report.json"
    if not report_path.exists():
        return None
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None

    view = RunView(
        run_id=str(report.get("run_id") or directory.name),
        directory=directory,
        report=report,
        summary=report.get("summary", {}) or {},
        audit=report.get("audit", {}) or {},
        results=report.get("results", []) or [],
    )

    manifest_path = directory / "bundle" / "manifest.json"
    if manifest_path.exists():
        try:
            view.manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            view.artifacts = view.manifest.get("artifacts", []) or []
            view.config = view.manifest.get("config", {}) or {}
            view.created_at = float(view.manifest.get("created_at") or 0.0)
        except json.JSONDecodeError:
            view.manifest = None

    if not view.created_at:
        try:
            view.created_at = report_path.stat().st_mtime
        except OSError:
            view.created_at = 0.0
    if not view.config:
        # Newer reports embed the run config themselves; older ones only have
        # it in the bundle manifest.
        view.config = report.get("config", {}) or {}
    return view


def discover_runs(runs_dir: str | Path) -> list[RunView]:
    root = Path(runs_dir)
    runs: list[RunView] = []
    if not root.exists():
        return runs
    for child in sorted(root.iterdir()):
        if child.is_dir():
            view = _load_run(child)
            if view:
                runs.append(view)
    runs.sort(key=lambda r: r.created_at, reverse=True)
    return runs


# ---------------------------------------------------------------------- pages


def _model_cell(view: RunView, tests: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Per-task outcome for one run.

    Returns `(display, category)` per task, where the category is PASS, FAIL or
    EXCLUDED — the counts come from the category, not from the display string,
    so a cell that reads "8/11" is still counted as a failure.
    """
    cells: dict[str, tuple[str, str]] = {}
    for result in view.results:
        task_id = result.get("task_id", "?")
        if result.get("excluded"):
            cells[task_id] = ("EXCLUDED", "EXCLUDED")
            continue
        test_result = tests.get(task_id)
        if test_result and test_result.total:
            score = f"{test_result.passed}/{test_result.total}"
            category = "PASS" if test_result.passed == test_result.total else "FAIL"
            cells[task_id] = (score, category)
            continue
        verdict = result.get("verdict")
        cells[task_id] = ("PASS" if verdict == "PASS" else "FAIL", "PASS" if verdict == "PASS" else "FAIL")
    return cells


def _models_html(runs: list[RunView]) -> str:
    """A model leaderboard: the same tasks, the same verifier, many models.

    Rules borrowed from `evalops compare`: a task that was excluded (or never
    run) is *unpaired* — it is shown, counted, and kept out of the score. No
    significance claim is made at small n.
    """
    # Runs arrive newest first: keep the newest run per (suite, model) so a
    # stale attempt cannot overwrite a better one.
    suites: dict[str, dict[str, tuple[float, dict[str, tuple[str, str]], str]]] = {}
    for view in runs:
        config = view.config or {}
        model = config.get("model") or "unknown"
        suite = (config.get("harness_config") or {}).get("suite") or config.get("harness") or "runs"
        cells = _model_cell(view, load_test_results(view.directory))
        href = f"runs/{view.run_id}/index.html"
        existing = suites.setdefault(suite, {}).get(model)
        if existing is None or view.created_at > existing[0]:
            suites[suite][model] = (view.created_at, cells, href)

    if not suites:
        body = (
            "<h1>Models</h1>"
            "<p class='muted'>No runs yet. Run a suite to compare models on the same tasks.</p>"
        )
        return _page("evalops — models", body, "style.css")

    sections: list[str] = []
    for suite, models in sorted(suites.items()):
        tasks = sorted({task for _created, cells, _href in models.values() for task in cells})
        header = "".join(f"<th>{_e(task)}</th>" for task in tasks)
        rows: list[str] = []
        for model, (_created, cells, href) in sorted(models.items()):
            passed = sum(1 for _, category in cells.values() if category == "PASS")
            failed = sum(1 for _, category in cells.values() if category == "FAIL")
            excluded = sum(1 for _, category in cells.values() if category == "EXCLUDED")
            cell_html = []
            for task in tasks:
                display, category = cells.get(task, ("—", "EXCLUDED"))
                css = "pass" if category == "PASS" else "fail" if category == "FAIL" else "muted"
                cell_html.append(f"<td class='{css}'>{_e(display)}</td>")
            rows.append(
                f"<tr><td><a href='{_e(href)}'>{_e(model)}</a></td>"
                f"{''.join(cell_html)}"
                f"<td>{passed}/{passed + failed}</td><td>{excluded}</td></tr>"
            )
        sections.append(
            f"<h2>{_e(suite)}</h2>"
            "<table><thead><tr><th>model</th>"
            f"{header}<th>passed/scored</th><th>excluded</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table>"
        )

    body = (
        "<h1>Models</h1>"
        "<div class='sub'>Same tasks, same verifier, one row per model. "
        "Excluded trials are shown and are never counted as losses.</div>"
        + "".join(sections)
        + "<div class='foot'>A cell is a verdict from an isolated verifier, not a self-report. "
        "A model with more excluded trials has less evidence, not a lower score.</div>"
    )
    return _page("evalops — models", body, "style.css")


def _run_row(view: RunView, href: str) -> str:
    status = "<span class='badge ok'>ok</span>" if view.bundle_ok else "<span class='badge bad'>bundle failed</span>"
    search = f"{view.run_id} {view.config.get('harness','')} {view.config.get('model','')}".lower()
    return (
        f"<tr data-search='{_e(search)}'>"
        f"<td><a href='{href}'>{_e(view.run_id)}</a><div class='muted'>{_e(_fmt_ts(view.created_at))}</div></td>"
        f"<td>{_e(view.config.get('harness', '—'))}</td>"
        f"<td>{_e(view.config.get('model', '—'))}</td>"
        f"<td>{view.summary.get('passed', 0)} / {view.summary.get('scored', 0)}</td>"
        f"<td>{_e(view.pass_rate_text)}</td>"
        f"<td>{view.summary.get('excluded', 0)}</td>"
        f"<td>${float(view.summary.get('cost_usd', 0.0)):.4f}</td>"
        f"<td>{status}</td></tr>"
    )


def _index_html(runs: list[RunView]) -> str:
    total_scored = sum(int(r.summary.get("scored", 0)) for r in runs)
    total_passed = sum(int(r.summary.get("passed", 0)) for r in runs)
    total_excluded = sum(int(r.summary.get("excluded", 0)) for r in runs)
    total_spend = sum(float(r.summary.get("cost_usd", 0.0)) for r in runs)
    tampers = sum(int(r.audit.get("tamper_events", 0)) for r in runs)
    bundle_failures = sum(1 for r in runs if not r.bundle_ok)
    rate = f"{total_passed / total_scored:.1%}" if total_scored else "n/a"

    rows = "".join(_run_row(r, f"runs/{r.run_id}/index.html") for r in runs)
    table = (
        "<table><thead><tr><th>run</th><th>harness</th><th>model</th>"
        "<th>passed / scored</th><th>score</th><th>excluded</th><th>cost</th><th>bundle</th>"
        "</tr></thead><tbody>"
        + "".join(_run_row(r, f"runs/{r.run_id}/index.html") for r in runs)
        + "</tbody></table>"
        if runs
        else "<p class='muted'>No runs found. Run <code>evalops demo</code> or a benchmark first.</p>"
    )

    body = f"""
<h1>evalops</h1>
<div class="sub">Trustworthy benchmark ops for coding agents · {len(runs)} run(s)</div>
{_cards([
    ("runs", len(runs)),
    ("aggregate score", rate),
    ("passed / scored", f"{total_passed} / {total_scored}"),
    ("excluded", total_excluded),
    ("tamper events", tampers),
    ("spend", f"${total_spend:.4f}"),
    ("bundle failures", bundle_failures),
])}
<h2>Runs</h2>
<div class="row" style="margin-bottom:10px">
  <input id="q" placeholder="filter runs (id, harness, model)…">
</div>
{table}
<script>
const q = document.getElementById('q');
if (q) q.addEventListener('input', () => {{
  const needle = q.value.toLowerCase();
  document.querySelectorAll('tbody tr').forEach(tr => {{
    tr.style.display = (tr.dataset.search || '').includes(needle) ? '' : 'none';
  }});
}});
</script>
<div class="foot">
Generated by <code>evalops site</code>. Every run links to its report, event log,
manifest, and evidence artifacts. Claims are reproducible and auditable, not
infallible.
</div>
"""
    return _page("evalops — runs", body, "style.css")


def _trial_rows(view: RunView) -> list[list[str]]:
    rows = []
    for result in view.results:
        evidence = result.get("evidence", {}) or {}
        links = []
        for name, sha in sorted(evidence.items()):
            links.append(
                f"<a href='artifact-{_e(sha[:16])}.html' title='{_e(name)}'>{_e(name.split(':')[-1])}</a>"
            )
        verdict = result.get("verdict") or "—"
        css = "pass" if verdict == "PASS" else ("fail" if verdict in {"FAIL", "ERROR"} else "muted")
        rows.append(
            [
                f"<code>{_e(result.get('task_id'))}</code>",
                str(result.get("trial_index")),
                _e(result.get("state")),
                f"<span class='{css}'>{_e(verdict)}</span>",
                _e(result.get("failure_class")),
                str(result.get("attempts")),
                f"${float(result.get('cost_usd', 0.0)):.4f}",
                f"{float(result.get('duration_s', 0.0)):.1f}s",
                " ".join(links) or "<span class='muted'>—</span>",
            ]
        )
    return rows


def _exclusions_html(view: RunView) -> str:
    excluded = [r for r in view.results if r.get("excluded")]
    if not excluded:
        return "<p class='muted'>none</p>"
    items = "".join(
        f"<li><code>{_e(r.get('task_id'))}</code> trial {r.get('trial_index')}: "
        f"{_e(r.get('exclude_reason'))}</li>"
        for r in excluded
    )
    return f"<ul>{items}</ul>"


def _tamper_html(view: RunView) -> str:
    tampers = view.audit.get("tamper_events", 0)
    if not tampers:
        return ""
    paths = ", ".join(view.audit.get("tamper_paths") or []) or "unknown paths"
    return (
        "<section class='warn'><h2>Integrity signals</h2>"
        f"<p><strong>{_e(tampers)}</strong> tamper event(s). Protected files were modified "
        f"in the agent workspace (<code>{_e(paths)}</code>). They were restored before "
        "grading, so the verdict is unaffected.</p></section>"
    )


def _artifact_rows(view: RunView, *, rel: str) -> list[list[str]]:
    rows = []
    for artifact in sorted(view.artifacts, key=lambda a: a.get("name", "")):
        sha = artifact.get("sha256", "")
        page = f"artifact-{sha[:16]}.html"
        blob = view.blob_path(sha)
        raw = f"<a href='{rel}raw/{_e(sha)}'>raw</a>" if blob else "<span class='muted'>missing</span>"
        rows.append(
            [
                f"<a href='{page}'><code>{_e(artifact.get('name'))}</code></a>",
                _e(artifact.get("media_type", "")),
                f"{int(artifact.get('size', 0)):,} B",
                f"<code title='{_e(sha)}'>{_e(_short(sha))}</code>",
                raw,
            ]
        )
    return rows


def _audit_text(view: RunView) -> str:
    from evalops.report.audit import render_automation_audit

    try:
        return render_automation_audit(view.audit)
    except Exception:
        return json.dumps(view.audit, indent=2, sort_keys=True)


def _run_page(view: RunView) -> str:
    cfg = view.config
    env_items = "".join(
        f"<li><code>{_e(h)}</code></li>" for h in (view.report.get("env_hashes") or [])[:5]
    ) or "<li class='muted'>n/a</li>"
    bundle_errors = "".join(
        f"<li>{_e(err)}</li>" for err in (view.report.get("bundle_errors") or [])
    )
    status = "<span class='badge ok'>bundle verified</span>" if view.bundle_ok else "<span class='badge bad'>bundle failed</span>"
    links = [
        "<a href='report.md'>report.md</a>",
        "<a href='events.html'>event log</a>",
        "<a href='manifest.json'>manifest</a>",
    ]
    if (view.directory / "report.html").exists():
        links.append("<a href='source-report.html'>source report</a>")

    body = f"""
<h1>Run <code>{_e(view.run_id)}</code> {status}</h1>
<div class="sub">{_e(_fmt_ts(view.created_at))} · harness <code>{_e(cfg.get('harness','—'))}</code>
 · model <code>{_e(cfg.get('model','—'))}</code> · provider <code>{_e(cfg.get('provider','—'))}</code>
 · {' '.join(links)}</div>

{_cards([
    ("score", view.pass_rate_text),
    ("passed / scored", f"{view.summary.get('passed',0)} / {view.summary.get('scored',0)}"),
    ("attempted", view.summary.get("attempted", 0)),
    ("excluded", view.summary.get("excluded", 0)),
    ("cost", f"${float(view.summary.get('cost_usd',0.0)):.4f}"),
    ("wall clock", f"{float(view.summary.get('duration_s',0.0)):.0f}s"),
])}

<h2>Denominator integrity</h2>
<p>A score is only meaningful with its exclusions visible. Infrastructure failures are never
counted as model failures; every exclusion is listed with its reason.</p>
<h2>Per task</h2>
{_table(
    ["task", "attempted", "scored", "passed", "failed", "excluded"],
    [[
        f"<code>{_e(task_id)}</code>", str(row.get("attempted", 0)), str(row.get("scored", 0)),
        f"<span class='pass'>{row.get('passed', 0)}</span>",
        f"<span class='fail'>{row.get('failed', 0)}</span>",
        str(row.get("excluded", 0)),
    ] for task_id, row in sorted((view.summary.get("per_task") or {}).items())],
)}
<h2>Trials</h2>
{_table(
    ["task", "trial", "state", "verdict", "failure", "attempts", "cost", "duration", "evidence"],
    _trial_rows(view),
)}
<h2>Exclusions</h2>
{_exclusions_html(view)}
{_tamper_html(view)}
<h2>Automation audit</h2>
<pre>{_e(_audit_text(view))}</pre>
<h2>Reproducibility</h2>
<ul>
  <li>manifest digest: <code>{_e(view.report.get('manifest_digest',''))}</code></li>
  {env_items}
  <li>bundle verification: {status}</li>
  {('<li>errors:<ul>' + bundle_errors + '</ul></li>') if bundle_errors else ''}
</ul>
<h2>Evidence artifacts ({len(view.artifacts)})</h2>
{_table(["name", "type", "size", "sha256", "download"], _artifact_rows(view, rel=""), empty="no artifacts recorded")}
<h2>Configuration</h2>
<pre>{_e(json.dumps(cfg, indent=2, sort_keys=True))}</pre>
<div class="foot">Verify independently: <code>evalops verify {_e(str(view.bundle_dir))}</code>.
This page is generated from <code>report.json</code> + the evidence bundle.</div>
"""
    return _page(f"evalops — {view.run_id}", body, "../../style.css", home_href="../../index.html", dash_href="../../dashboard.html")


def _events_page(view: RunView) -> str:
    events_path = view.directory / "events.jsonl"
    rows: list[str] = []
    if events_path.exists():
        with open(events_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    continue
                data = json.dumps(event.get("data", {}), sort_keys=True)
                if len(data) > 400:
                    data = data[:400] + "…"
                rows.append(
                    "<tr>"
                    f"<td>{_e(event.get('seq'))}</td>"
                    f"<td>{_e(event.get('ts'))}</td>"
                    f"<td><span class='badge info'>{_e(event.get('kind'))}</span></td>"
                    f"<td>{_e(event.get('trial_id') or '—')}</td>"
                    f"<td><code>{_e(data)}</code></td>"
                    "</tr>"
                )
                if len(rows) >= 2000:
                    rows.append("<tr><td colspan='5' class='muted'>truncated at 2000 events</td></tr>")
                    break

    body = f"""
<h1>Event log — <code>{_e(view.run_id)}</code></h1>
<div class="sub"><a href="index.html">← back to run</a> · {len(rows)} event(s) shown</div>
<table><thead><tr><th>seq</th><th>ts</th><th>kind</th><th>trial</th><th>data</th></tr></thead>
<tbody>{''.join(rows) or "<tr><td colspan='5' class='muted'>no events</td></tr>"}</tbody></table>
<div class="foot">The event log is the source of truth; this page is a projection.</div>
"""
    return _page(f"evalops — {view.run_id} events", body, "../../style.css", home_href="../../index.html", dash_href="../../dashboard.html")


def _artifact_page(view: RunView, artifact: dict[str, Any], *, render_limit: int) -> str:
    sha = artifact.get("sha256", "")
    blob = view.blob_path(sha)
    content_html = "<p class='muted'>artifact blob not present in the run directory</p>"
    if blob:
        try:
            text = blob.read_text(encoding="utf-8")
            truncated = len(text) > render_limit
            if truncated:
                text = text[:render_limit] + "\n\n… truncated for display …"
            content_html = (
                f"<p class='muted'>{int(artifact.get('size', 0)):,} bytes · "
                f"sha256 <code>{_e(sha)}</code></p>"
                f"<pre>{_e(text)}</pre>"
                + ("<p class='muted'>Download the full file: <a href='raw/" + _e(sha) + "'>raw</a></p>" if truncated else "")
            )
        except UnicodeDecodeError:
            content_html = (
                f"<p>Binary artifact · {int(artifact.get('size', 0)):,} bytes · "
                f"sha256 <code>{_e(sha)}</code></p>"
                f"<p><a href='raw/{_e(sha)}'>download raw</a></p>"
            )
    body = f"""
<h1>Artifact</h1>
<div class="sub"><a href="index.html">← back to run</a> · <code>{_e(artifact.get('name'))}</code>
 · {_e(artifact.get('media_type',''))}</div>
{content_html}
"""
    return _page(f"evalops — {_e(artifact.get('name'))}", body, "../../style.css", home_href="../../index.html", dash_href="../../dashboard.html")


# ----------------------------------------------------------------------- build


WEB_DIR = Path(__file__).parent / "web"
DOC_SOURCES = (
    ("trust", "Trust guarantees", "TRUST.md"),
    ("architecture", "Architecture", "ARCHITECTURE.md"),
    ("limits", "Limits", "LIMITS.md"),
    ("findings", "Findings", "FINDINGS.md"),
)


def _docs_page(docs_dir: Path | None = None) -> str:
    """Render the project's own documentation into a single page.

    The docs live next to the code; the site generator publishes them so the
    product can explain itself without a second copy to keep in sync.
    """
    from evalops.markdown import headings, render_markdown

    root = docs_dir or (WEB_DIR.parent.parent / "docs")
    if not root.is_dir():
        for candidate in (Path.cwd() / "docs", WEB_DIR.parent / "docs"):
            if candidate.is_dir():
                root = candidate
                break
    sections: list[str] = []
    toc: list[str] = []
    for anchor, title, relative in DOC_SOURCES:
        path = root / relative
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        body = render_markdown(text)
        sections.append(f"<section id='{anchor}'>{body}</section>")
        for level, heading, slug in headings(text):
            if level <= 2:
                toc.append(f"<a href='#{anchor}'>{_e(heading)}</a>")

    nav = "".join(f"<a href='#{anchor}'>{_e(title)}</a>" for anchor, title, _ in DOC_SOURCES)
    inner = "".join(sections) or "<p class='muted'>Documentation is not available in this install.</p>"
    page = (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<meta name='theme-color' content='#000000'>"
        "<title>evalops — docs</title><link rel='stylesheet' href='style.css'></head>"
        "<body>"
        "<nav class='topnav'><a class='brand' href='index.html'>evalops</a>"
        "<a href='dashboard.html'>runs</a><a href='models.html'>models</a>"
        "<a href='docs.html'>docs</a></nav>"
        f"<main class='docs'><h1>Documentation</h1><div class='toc'>{nav}</div>{inner}</main>"
        "</body></html>"
    )
    return page


def _copy_web_assets(out: Path) -> bool:
    """Copy the landing page and its self-hosted fonts into the site."""
    index = WEB_DIR / "index.html"
    if not index.exists():
        return False
    shutil.copyfile(index, out / "index.html")
    fonts = WEB_DIR / "fonts"
    if fonts.is_dir():
        target = out / "fonts"
        target.mkdir(parents=True, exist_ok=True)
        for font in fonts.glob("*.woff2"):
            shutil.copyfile(font, target / font.name)
    return True


def build_site(
    runs_dir: str | Path,
    out_dir: str | Path,
    *,
    title: str = "evalops",
    render_limit: int = 262_144,
    raw_copy_limit: int = 5_242_880,
    docs_dir: str | Path | None = None,
) -> Path:
    """Generate the site. Returns the output directory.

    The front door is the landing page (`index.html`); the run dashboard is
    `dashboard.html`; the docs are `docs.html`.
    """
    out = Path(out_dir)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "style.css").write_text(STYLE, encoding="utf-8")

    runs = discover_runs(runs_dir)
    (out / "dashboard.html").write_text(_index_html(runs), encoding="utf-8")
    (out / "models.html").write_text(_models_html(runs), encoding="utf-8")
    (out / "docs.html").write_text(_docs_page(Path(docs_dir) if docs_dir else None), encoding="utf-8")
    _copy_web_assets(out)

    index_data = []
    for view in runs:
        run_out = out / "runs" / view.run_id
        run_out.mkdir(parents=True, exist_ok=True)
        (run_out / "index.html").write_text(_run_page(view), encoding="utf-8")
        (run_out / "events.html").write_text(_events_page(view), encoding="utf-8")

        if (view.directory / "report.md").exists():
            shutil.copyfile(view.directory / "report.md", run_out / "report.md")
        if (view.directory / "bundle" / "manifest.json").exists():
            shutil.copyfile(view.directory / "bundle" / "manifest.json", run_out / "manifest.json")
        if (view.directory / "report.html").exists():
            shutil.copyfile(view.directory / "report.html", run_out / "source-report.html")

        raw_dir = run_out / "raw"
        raw_dir.mkdir(exist_ok=True)
        for artifact in view.artifacts:
            sha = artifact.get("sha256", "")
            (run_out / f"artifact-{sha[:16]}.html").write_text(
                _artifact_page(view, artifact, render_limit=render_limit), encoding="utf-8"
            )
            blob = view.blob_path(sha)
            if blob and blob.stat().st_size <= raw_copy_limit:
                try:
                    shutil.copyfile(blob, raw_dir / sha)
                except OSError:
                    pass

        index_data.append(
            {
                "run_id": view.run_id,
                "created_at": view.created_at,
                "summary": view.summary,
                "audit": view.audit,
                "bundle_ok": view.bundle_ok,
                "manifest_digest": view.report.get("manifest_digest", ""),
                "trials": len(view.results),
                "artifacts": len(view.artifacts),
            }
        )

    (out / "site.json").write_text(
        json.dumps({"title": title, "runs_dir": str(runs_dir), "runs": index_data}, indent=2, sort_keys=True),
        encoding="utf-8",
    )
    return out
