"""Run reports: score with denominator integrity, per-task detail, evidence.

The report is a product surface, not an afterthought. It always answers:
what was attempted, what was scored, what was excluded and why, what it cost,
and can you audit the claim. (Design doc §3, §5.)
"""

from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path

from evalops.core.models import RunConfig, TrialResult, TrialState, Verdict
from evalops.report.audit import build_automation_audit, render_automation_audit


def build_summary(results: list[TrialResult]) -> dict:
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
        "duration_s": round(sum(r.duration_s for r in results), 3),
        "per_task": per_task,
    }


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
        f"agent spend **${summary['cost_usd']:.4f}** · agent wall-clock {summary['duration_s']:.1f}s"
    )
    lines.append("")
    lines.append("## Automation audit")
    lines.append("")
    lines.append(render_automation_audit(audit))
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
    md_path = run_path / "report.md"
    json_path = run_path / "report.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(
        json.dumps(
            {
                "run_id": run_id,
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
    return str(md_path), str(json_path)


__all__ = ["build_summary", "render_report_markdown", "write_report", "build_automation_audit"]
