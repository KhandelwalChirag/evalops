"""Run reports: score with denominator integrity, per-task detail, evidence.

The report is a product surface, not an afterthought. It always answers:
what was attempted, what was scored, what was excluded and why, what it cost,
and can you audit the claim. (Design doc §3, §5.)
"""

from __future__ import annotations

import html as html_lib
import json
import time
from collections import Counter
from pathlib import Path

from evalops.core.models import RunConfig, TrialResult, TrialState, Verdict
from evalops.report.audit import (
    build_automation_audit,
    render_automation_audit,
    trial_price_known,
    trial_unknown_price_calls,
)
from evalops.report.compare import capability_key, harness_capabilities


def build_summary(
    results: list[TrialResult], *, unknown_price_calls: int | None = None
) -> dict:
    scored = [r for r in results if r.state == TrialState.VERDICT and not r.excluded]
    passed = [r for r in scored if r.verdict == Verdict.PASS]
    failed = [r for r in scored if r.verdict == Verdict.FAIL]
    errored = [r for r in scored if r.verdict == Verdict.ERROR]
    excluded = [r for r in results if r.excluded]

    per_task: dict[str, dict] = {}
    for result in results:
        row = per_task.setdefault(
            result.task_id,
            {"attempted": 0, "scored": 0, "passed": 0, "failed": 0, "excluded": 0},
        )
        row["attempted"] += 1
        if result.excluded:
            row["excluded"] += 1
        elif result.state == TrialState.VERDICT:
            row["scored"] += 1
            if result.verdict == Verdict.PASS:
                row["passed"] += 1
            elif result.verdict == Verdict.FAIL:
                row["failed"] += 1

    pass_rate = (len(passed) / len(scored)) if scored else None
    # Cost truth travels in each trial's gateway receipt (and survives resume).
    # An explicit count is still accepted for callers building a summary from
    # results that predate that evidence key.
    receipt_unknown = sum(trial_unknown_price_calls(r) for r in results)
    unknown = max(int(unknown_price_calls or 0), receipt_unknown)
    receipt_known = all(trial_price_known(r) for r in results)
    return {
        "attempted": len(results),
        "scored": len(scored),
        "passed": len(passed),
        "failed": len(failed),
        "errored": len(errored),
        "excluded": len(excluded),
        "pass_rate": round(pass_rate, 4) if pass_rate is not None else None,
        "excluded_by_class": dict(Counter(r.failure_class.value for r in excluded)),
        "cost_usd": round(sum(r.cost_usd for r in results), 6),
        # A zero cost from an unknown-price model is not a price. Carry the
        # truth next to the number so no renderer can silently print $0.0000.
        "unknown_price_calls": unknown,
        "price_known": unknown == 0 and receipt_known,
        "duration_s": round(sum(r.duration_s for r in results), 3),
        "per_task": per_task,
    }


def count_unknown_price_calls(
    results: list[TrialResult], artifacts_dir: str | Path
) -> int:
    """Count unknown-price calls from the bundled gateway transcripts.

    The v1 trial runner records the transcript as an evidence artifact; the
    report is allowed to read it so cost truth comes from the same calls the
    audit can replay.
    """
    root = Path(artifacts_dir)
    seen: set[str] = set()
    unknown = 0
    for result in results:
        digest = str(result.evidence.get("gateway_log") or "")
        if not digest or digest in seen:
            continue
        seen.add(digest)
        path = root / digest
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not record.get("price_known", True):
                unknown += 1
    return unknown


def _with_cost_truth(
    summary: dict, results: list[TrialResult], run_dir: str | Path
) -> dict:
    """Enrich a pre-built summary with transcript-backed price truth."""
    summary = dict(summary)
    detected = count_unknown_price_calls(results, Path(run_dir) / "bundle" / "artifacts")
    unknown = max(int(summary.get("unknown_price_calls") or 0), detected)
    summary["unknown_price_calls"] = unknown
    summary["price_known"] = unknown == 0 and bool(summary.get("price_known", True))
    return summary


def _cost_truth(summary: dict) -> str:
    unknown = int(summary.get("unknown_price_calls") or 0)
    if unknown:
        calls = "call" if unknown == 1 else "calls"
        return f"**unknown** — {unknown} unknown-price {calls} (not $0.0000)"
    if summary.get("price_known") is False:
        return "**unknown** — price unavailable (not $0.0000)"
    return f"**${summary['cost_usd']:.4f}**"


def _render_audit_text(audit: dict, summary: dict) -> str:
    """Render audit spend from the same price truth as the report summary."""
    enriched = dict(audit)
    unknown = int(summary.get("unknown_price_calls") or 0)
    enriched["unknown_price_calls"] = max(
        int(enriched.get("unknown_price_calls") or 0), unknown
    )
    enriched["price_known"] = int(enriched["unknown_price_calls"]) == 0
    return render_automation_audit(enriched)


def _per_task_table(summary: dict) -> str:
    lines = ["| task | attempted | scored | passed | failed | excluded |", "|---|---|---|---|---|---|"]
    for task_id, row in sorted(summary["per_task"].items()):
        lines.append(
            f"| {task_id} | {row['attempted']} | {row['scored']} | {row['passed']} | {row['failed']} | {row['excluded']} |"
        )
    return "\n".join(lines)


def render_report_markdown(
    *,
    run_id: str,
    config: RunConfig,
    summary: dict,
    results: list[TrialResult],
    audit: dict,
    manifest_digest: str,
    env_hashes: list[str],
    bundle_ok: bool,
    bundle_errors: list[str],
) -> str:
    pass_rate = summary["pass_rate"]
    score_line = f"{pass_rate:.1%}" if pass_rate is not None else "n/a (no scored trials)"

    lines: list[str] = []
    lines.append(f"# Run report — `{run_id}`")
    lines.append("")
    lines.append(f"generated: {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}")
    lines.append("")
    lines.append("## Score (denominator integrity)")
    lines.append("")
    lines.append(
        f"**{score_line}** — {summary['passed']} passed / {summary['scored']} scored "
        f"· attempted {summary['attempted']} · excluded {summary['excluded']}"
    )
    lines.append("")
    lines.append(
        "A score is only meaningful with its exclusions visible. Every excluded trial is "
        "listed below with a reason; infrastructure failures are never counted as model failures."
    )
    lines.append("")
    lines.append("## Configuration")
    lines.append("")
    lines.append("```json")
    lines.append(json.dumps(config.to_dict(), indent=2, sort_keys=True))
    lines.append("```")
    lines.append("")
    lines.append("## Per-task")
    lines.append("")
    lines.append(_per_task_table(summary))
    lines.append("")

    excluded = [r for r in results if r.excluded]
    if excluded:
        lines.append("## Exclusions")
        lines.append("")
        for r in excluded:
            lines.append(f"- `{r.task_id}` trial {r.trial_index}: {r.exclude_reason}")
        lines.append("")

    tampered = [r for r in results if "tamper" in r.evidence]
    if tampered:
        lines.append("## Integrity signals")
        lines.append("")
        for r in tampered:
            lines.append(
                f"- `{r.task_id}` trial {r.trial_index}: verifier-protected files were modified "
                f"in the agent workspace (restored before grading; verdict unaffected)."
            )
        lines.append("")

    lines.append("## Cost")
    lines.append("")
    lines.append(
        f"agent spend {_cost_truth(summary)} · agent wall-clock {summary['duration_s']:.1f}s"
    )
    lines.append("")
    lines.append("## Automation audit")
    lines.append("")
    lines.append(_render_audit_text(audit, summary))
    lines.append("")
    lines.append("## Reproducibility")
    lines.append("")
    lines.append(f"- manifest digest: `{manifest_digest}`")
    for env_hash in env_hashes[:5]:
        lines.append(f"- environment tree hash: `{env_hash}`")
    if not env_hashes:
        lines.append("- environment tree hash: n/a")
    lines.append(f"- evidence bundle verification: {'OK' if bundle_ok else 'FAILED'}")
    for error in bundle_errors:
        lines.append(f"  - {error}")
    lines.append("")
    lines.append(
        "This run's claim is **reproducible and auditable**, not infallible: "
        "re-run `evalops verify <bundle>` to recompute every hash."
    )
    lines.append("")
    return "\n".join(lines)


def render_report_html(
    *,
    run_id: str,
    config: RunConfig,
    summary: dict,
    results: list[TrialResult],
    audit: dict,
    manifest_digest: str,
    env_hashes: list[str],
    bundle_ok: bool,
    bundle_errors: list[str],
) -> str:
    def esc(value) -> str:
        return html_lib.escape(str(value))

    pass_rate = summary["pass_rate"]
    score_text = f"{pass_rate:.1%}" if pass_rate is not None else "n/a"

    task_rows = "".join(
        "<tr>"
        f"<td>{esc(task_id)}</td><td>{row['attempted']}</td><td>{row['scored']}</td>"
        f"<td class='pass'>{row['passed']}</td><td class='fail'>{row['failed']}</td>"
        f"<td>{row['excluded']}</td></tr>"
        for task_id, row in sorted(summary["per_task"].items())
    )

    excluded = [r for r in results if r.excluded]
    exclusion_rows = "".join(
        f"<li><code>{esc(r.task_id)}</code> trial {r.trial_index}: {esc(r.exclude_reason)}</li>"
        for r in excluded
    ) or "<li class='muted'>none</li>"

    tampered = [r for r in results if "tamper" in r.evidence]
    tamper_html = ""
    if tampered:
        items = "".join(
            f"<li><code>{esc(r.task_id)}</code> trial {r.trial_index}</li>" for r in tampered
        )
        tamper_html = (
            "<section class='warn'><h2>Integrity signals</h2>"
            "<p>Verifier-protected files were modified in the agent workspace. "
            "They were restored before grading, so the verdict is unaffected.</p>"
            f"<ul>{items}</ul></section>"
        )

    env_items = "".join(f"<li><code>{esc(h)}</code></li>" for h in env_hashes[:5]) or "<li class='muted'>n/a</li>"
    error_items = "".join(f"<li>{esc(e)}</li>" for e in bundle_errors)
    audit_text = _render_audit_text(audit, summary)
    config_json = esc(json.dumps(config.to_dict(), indent=2, sort_keys=True))
    unknown_prices = int(summary.get("unknown_price_calls") or 0)
    if unknown_prices or summary.get("price_known") is False:
        calls = "call" if unknown_prices == 1 else "calls"
        note = (
            f"{unknown_prices} unknown-price {calls}"
            if unknown_prices
            else "price unavailable"
        )
        cost_card = (
            "<div class=\"card\"><div class=\"k\">cost</div>"
            "<div class=\"v\">unknown</div>"
            f"<div class=\"note\">{note}</div></div>"
        )
    else:
        cost_card = (
            "<div class=\"card\"><div class=\"k\">cost</div>"
            f"<div class=\"v\">${summary['cost_usd']:.4f}</div></div>"
        )
    status_class = "ok" if bundle_ok else "bad"
    status_text = "bundle verified" if bundle_ok else "bundle FAILED"

    css = """
    :root { color-scheme: dark; }
    * { box-sizing: border-box; }
    body { margin: 0; background:#0b0e14; color:#d7dce5;
           font: 15px/1.55 ui-monospace, SFMono-Regular, Menlo, monospace; }
    main { max-width: 980px; margin: 0 auto; padding: 40px 24px 80px; }
    h1 { font-size: 24px; margin: 0 0 4px; color:#fff; }
    h2 { font-size: 15px; text-transform: uppercase; letter-spacing:.08em;
         color:#8b96a8; margin: 34px 0 10px; }
    .sub { color:#8b96a8; margin-bottom: 26px; }
    .badge { display:inline-block; padding:3px 10px; border-radius:999px;
             font-size:12px; margin-left:8px; }
    .badge.ok { background:#0f2e1c; color:#63e6a4; border:1px solid #1f6b43; }
    .badge.bad { background:#331416; color:#ff8a93; border:1px solid #7a2630; }
    .cards { display:grid; grid-template-columns: repeat(auto-fit,minmax(150px,1fr)); gap:12px; }
    .card { background:#121722; border:1px solid #1f2735; border-radius:10px; padding:14px 16px; }
    .card .k { color:#8b96a8; font-size:12px; text-transform:uppercase; letter-spacing:.06em; }
    .card .v { font-size:24px; color:#fff; margin-top:4px; }
    .card .note { color:#b7791f; font-size:12px; margin-top:4px; }
    table { width:100%; border-collapse:collapse; background:#121722;
            border:1px solid #1f2735; border-radius:10px; overflow:hidden; }
    th,td { padding:9px 12px; text-align:right; border-bottom:1px solid #1b222e; }
    th:first-child, td:first-child { text-align:left; }
    th { color:#8b96a8; font-size:12px; text-transform:uppercase; letter-spacing:.05em; }
    tr:last-child td { border-bottom:none; }
    .pass { color:#63e6a4; } .fail { color:#ff8a93; } .muted { color:#67707f; }
    pre { background:#0f131c; border:1px solid #1f2735; border-radius:10px;
          padding:14px; overflow:auto; font-size:13px; }
    ul { padding-left: 20px; }
    .warn { border-left:3px solid #b7791f; padding-left:14px; margin-top:28px; }
    .foot { margin-top:44px; color:#67707f; font-size:12px; }
    code { color:#9ecbff; }
    """

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>evalops report — {esc(run_id)}</title><style>{css}</style></head>
<body><main>
  <h1>evalops run report</h1>
  <div class="sub"><code>{esc(run_id)}</code> · generated {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}
    <span class="badge {status_class}">{esc(status_text)}</span></div>

  <div class="cards">
    <div class="card"><div class="k">score</div><div class="v">{esc(score_text)}</div></div>
    <div class="card"><div class="k">passed / scored</div><div class="v">{summary['passed']} / {summary['scored']}</div></div>
    <div class="card"><div class="k">attempted</div><div class="v">{summary['attempted']}</div></div>
    <div class="card"><div class="k">excluded</div><div class="v">{summary['excluded']}</div></div>
    {cost_card}
  </div>

  <h2>Denominator integrity</h2>
  <p>A score is only meaningful with its exclusions visible. Infrastructure failures are
     never counted as model failures; every exclusion is listed with a reason below.</p>

  <h2>Per task</h2>
  <table><thead><tr><th>task</th><th>attempted</th><th>scored</th><th>passed</th><th>failed</th><th>excluded</th></tr></thead>
  <tbody>{task_rows}</tbody></table>

  <h2>Exclusions</h2><ul>{exclusion_rows}</ul>
  {tamper_html}

  <h2>Automation audit</h2>
  <pre>{esc(audit_text)}</pre>

  <h2>Reproducibility</h2>
  <ul>
    <li>manifest digest: <code>{esc(manifest_digest)}</code></li>
    {env_items}
    <li>bundle verification: <span class="{status_class}">{esc(status_text)}</span></li>
    {error_items}
  </ul>

  <h2>Configuration</h2>
  <pre>{config_json}</pre>

  <div class="foot">Verify this report independently:
    <code>evalops verify &lt;bundle-dir&gt;</code>. Claims are reproducible and auditable,
    not infallible.</div>
</main></body></html>"""


def write_report(
    run_dir: str | Path,
    *,
    run_id: str,
    config: RunConfig,
    summary: dict,
    results: list[TrialResult],
    audit: dict,
    manifest_digest: str,
    env_hashes: list[str],
    bundle_ok: bool,
    bundle_errors: list[str],
) -> tuple[str, str]:
    run_path = Path(run_dir)
    summary = _with_cost_truth(summary, results, run_path)
    markdown = render_report_markdown(
        run_id=run_id,
        config=config,
        summary=summary,
        results=results,
        audit=audit,
        manifest_digest=manifest_digest,
        env_hashes=env_hashes,
        bundle_ok=bundle_ok,
        bundle_errors=bundle_errors,
    )
    html_report = render_report_html(
        run_id=run_id,
        config=config,
        summary=summary,
        results=results,
        audit=audit,
        manifest_digest=manifest_digest,
        env_hashes=env_hashes,
        bundle_ok=bundle_ok,
        bundle_errors=bundle_errors,
    )
    md_path = run_path / "report.md"
    json_path = run_path / "report.json"
    html_path = run_path / "report.html"
    # The same capability config and key a benchy bundle records, so
    # `evalops compare` can pair two runs this CLI wrote: without it every run
    # read as "unknown capability config" and no delta was ever produced. Only
    # the bounds `harness_config` actually carried are recorded — no default is
    # invented, and compare.py says which fields are missing.
    capabilities = harness_capabilities(dict(config.harness_config or {}))
    config_dict = config.to_dict()
    config_dict["capabilities"] = capabilities
    config_dict["comparability_key"] = capability_key(capabilities)
    md_path.write_text(markdown, encoding="utf-8")
    html_path.write_text(html_report, encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "config": config_dict,
                "summary": summary,
                "audit": audit,
                "manifest_digest": manifest_digest,
                "env_hashes": env_hashes,
                "bundle_ok": bundle_ok,
                "bundle_errors": bundle_errors,
                "results": [r.to_dict() for r in results],
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return str(md_path), str(json_path), str(html_path)


__all__ = [
    "build_summary",
    "count_unknown_price_calls",
    "render_report_markdown",
    "render_report_html",
    "write_report",
    "build_automation_audit",
]
