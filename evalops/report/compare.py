"""Paired comparison of two runs.

evalops' public claim is "reproducible and statistically paired", never "ground
truth". This module implements the second half: given two runs over the same
tasks, pair them task-by-task and report wins/losses/ties **without letting an
unmeasured task silently become a loss**.

Rules:
- A task is `PASS` only if it was scored and every scored trial passed.
- A task is `FAIL` if it was scored and any scored trial failed.
- A task is `EXCLUDED` if it has trials but none were scored, or `MISSING` if
  the run never selected it. Both are *unpaired*: they are shown, counted, and
  kept out of the win/loss arithmetic.
- No significance claim is made at small n. With one trial per task the output
  says so explicitly.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from evalops.core.hashing import hash_json
from evalops.report.audit import format_spend

PASS = "PASS"
FAIL = "FAIL"
EXCLUDED = "EXCLUDED"
MISSING = "MISSING"

_UNPAIRED = {EXCLUDED, MISSING}

# The capability fields the frozen contract can carry. A run records only the
# ones its writer knew: evalops' own `harness_config` holds a subset, a benchy
# manifest holds all of them. Missing means "not recorded", never "default".
CAPABILITY_FIELDS = (
    "resume",
    "network",
    "max_steps",
    "timeout_s",
    "multi_container",
    "gpu",
    "temperature",
    "tool_allowlist",
)


def recorded_capabilities(source: dict[str, Any]) -> dict[str, Any]:
    """The capability fields a run actually recorded; no default is invented.

    ``harness_config`` records the agent's own bounds with harness-specific
    names, so its timeout alias is folded onto the contract's ``timeout_s``.
    Anything absent stays absent: two runs that never recorded temperature must
    not silently hash as "temperature 0.0".
    """
    if not isinstance(source, dict):
        return {}
    recorded = {field: source[field] for field in CAPABILITY_FIELDS if field in source}
    if "timeout_s" not in recorded and "agent_timeout_s" in source:
        recorded["timeout_s"] = source["agent_timeout_s"]
    return recorded


def capability_key(capabilities: dict[str, Any]) -> str:
    """The comparability key over a recorded capability config."""
    return hash_json({"capabilities": capabilities}) if capabilities else ""


@dataclass
class TaskOutcome:
    task_id: str
    a: str
    b: str
    a_reason: str = ""
    b_reason: str = ""

    @property
    def paired(self) -> bool:
        return self.a not in _UNPAIRED and self.b not in _UNPAIRED

    @property
    def winner(self) -> str:
        if not self.paired:
            return "unpaired"
        if self.a == PASS and self.b != PASS:
            return "A"
        if self.b == PASS and self.a != PASS:
            return "B"
        return "tie"


@dataclass
class TaskTests:
    """Per-test results from a verifier's own report (CTRF), when it has one."""

    total: int = 0
    passed: int = 0
    failed: int = 0
    statuses: dict[str, str] = field(default_factory=dict)

    @property
    def score_text(self) -> str:
        return f"{self.passed}/{self.total}" if self.total else ""


def load_test_results(run_dir: str | Path) -> dict[str, TaskTests]:
    """Read per-test verdicts from a run's evidence bundle, if present.

    A task verdict is a blunt instrument: "FAIL" says nothing about *how* two
    models failed differently. The verifier's own test report does.
    """
    directory = Path(run_dir)
    report_path = directory / "report.json"
    if not report_path.exists():
        return {}
    try:
        data = json.loads(report_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}

    out: dict[str, TaskTests] = {}
    for result in data.get("results") or []:
        task_id = result.get("task_id")
        sha = (result.get("evidence") or {}).get("verifier_log:ctrf.json")
        if not task_id or not sha:
            continue
        blob = directory / "bundle" / "artifacts" / sha
        if not blob.exists():
            continue
        try:
            payload = json.loads(blob.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        report = payload.get("results") or {}
        summary = report.get("summary") or {}
        statuses = {
            str(test.get("name")): str(test.get("status"))
            for test in (report.get("tests") or [])
        }
        out[task_id] = TaskTests(
            total=int(summary.get("tests") or 0),
            passed=int(summary.get("passed") or 0),
            failed=int(summary.get("failed") or 0),
            statuses=statuses,
        )
    return out


@dataclass
class RunSide:
    run_id: str
    harness: str = "unknown"
    model: str = "unknown"
    bundle_ok: Optional[bool] = None
    cost_usd: float = 0.0
    unknown_price_calls: int = 0
    price_known: bool = True
    # The frozen capability config (step limit, timeout, tool allowlist,
    # temperature) and the key that binds it to the sealed run. Empty on a run
    # recorded before capability config was frozen.
    capabilities: dict[str, Any] = field(default_factory=dict)
    comparability_key: str = ""
    tasks: dict[str, TaskOutcome] = field(default_factory=dict)
    tests: dict[str, TaskTests] = field(default_factory=dict)


_UNKNOWN_CAPABILITIES = (
    "unknown capability config (no comparability_key or capability fields "
    "recorded) — a run from before capability config was frozen cannot be "
    "compared with a run that records one"
)

_LEGACY_ASSUMPTION = (
    "capability config is not recorded on either side (both runs predate the "
    "freeze); this comparison assumes they ran under the same step limit, "
    "timeout, tool allowlist and temperature"
)


@dataclass
class Comparison:
    a: RunSide
    b: RunSide
    rows: list[TaskOutcome] = field(default_factory=list)
    comparable: bool = True
    not_comparable_reason: str = ""
    # Set when the comparison is allowed on an assumption rather than on two
    # recorded capability configs; rendered next to the result, never dropped.
    warning: str = ""

    @property
    def paired(self) -> list[TaskOutcome]:
        if not self.comparable:
            return []
        return [r for r in self.rows if r.paired]

    @property
    def unpaired(self) -> list[TaskOutcome]:
        return [r for r in self.rows if not r.paired]

    @property
    def wins(self) -> dict[str, int]:
        if not self.comparable:
            return {"A": 0, "B": 0, "tie": 0}
        counts = {"A": 0, "B": 0, "tie": 0}
        for row in self.paired:
            counts[row.winner] += 1
        return counts


def load_run_side(run_dir: str | Path) -> RunSide:
    """Read the report a run already wrote; no re-computation, no Docker."""
    directory = Path(run_dir)
    report_path = directory / "report.json"
    if not report_path.exists():
        raise FileNotFoundError(f"no report.json in {directory} (is this a run directory?)")
    data = json.loads(report_path.read_text(encoding="utf-8"))

    config = _config_of(data)
    if not config:
        config = _config_from_events(directory)
    summary = data.get("summary") or {}
    if not isinstance(summary, dict):
        summary = {}
    cost = data.get("cost") or {}
    if not isinstance(cost, dict):
        cost = {}
    # An evalops run report carries `results`; a benchy evidence bundle's
    # report.json carries `trials` (same task/verdict/excluded fields).
    results = data.get("results") or data.get("trials") or []
    unknown = int(
        summary.get("unknown_price_calls") or cost.get("unknown_price_calls") or 0
    )
    if not unknown:
        # Older bundles predate summary price truth but still carry the
        # per-trial gateway receipt counters.
        for result in results:
            evidence = result.get("evidence") or {}
            try:
                unknown += max(0, int(evidence.get("unknown_price_calls") or 0))
            except (TypeError, ValueError):
                continue
    price_known = (
        bool(summary.get("price_known", cost.get("price_known", True))) and unknown == 0
    )
    capabilities = _recorded_capabilities_of(data, config)
    side = RunSide(
        run_id=data.get("run_id") or directory.name,
        harness=config.get("harness", "unknown"),
        model=config.get("model", "unknown"),
        bundle_ok=data.get("bundle_ok"),
        cost_usd=float(summary.get("cost_usd") or cost.get("evaluated_usd") or 0.0),
        unknown_price_calls=unknown,
        price_known=price_known,
        capabilities=capabilities,
        comparability_key=_comparability_key_of(data, config),
    )
    side.tasks = _task_statuses(results)
    side.tests = load_test_results(directory)
    return side


def _recorded_capabilities_of(data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """The capability config this run recorded, from wherever its writer put it.

    A benchy bundle records the resolved contract under ``config``/``run``; an
    evalops report records only the bounds it knew in ``config.harness_config``.
    The first source that yields anything wins, and the projection never fills a
    field the run did not record.
    """
    sealed = data.get("sealed")
    candidates: list[Any] = [
        data.get("capabilities"),
        config.get("capabilities"),
        sealed.get("capabilities") if isinstance(sealed, dict) else None,
        config.get("harness_config"),
    ]
    for candidate in candidates:
        if isinstance(candidate, dict):
            recorded = recorded_capabilities(candidate)
            if recorded:
                return recorded
    return {}


def _comparability_key_of(data: dict[str, Any], config: dict[str, Any]) -> str:
    """The recorded key, or "" when the run predates frozen capability config."""
    sealed = data.get("sealed")
    candidates = [
        data.get("comparability_key"),
        config.get("comparability_key"),
        sealed.get("comparability_key") if isinstance(sealed, dict) else "",
    ]
    for value in candidates:
        if isinstance(value, str) and value:
            return value
    return ""


def _config_of(data: dict[str, Any]) -> dict[str, Any]:
    """Runs written before `config` was added to report.json degrade to unknown."""
    config = data.get("config")
    return config if isinstance(config, dict) else {}


def _config_from_events(directory: Path) -> dict[str, Any]:
    """Older runs still carry their config in the event log's run.started."""
    events = directory / "events.jsonl"
    if not events.exists():
        return {}
    try:
        for line in events.read_text(encoding="utf-8").splitlines():
            entry = json.loads(line)
            if entry.get("kind") == "run.started":
                config = (entry.get("data") or {}).get("config")
                return config if isinstance(config, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}
    return {}


def _task_statuses(results: list[dict[str, Any]]) -> dict[str, TaskOutcome]:
    grouped: dict[str, list[dict[str, Any]]] = {}
    for result in results:
        task_id = result.get("task_id")
        if task_id:
            grouped.setdefault(task_id, []).append(result)

    statuses: dict[str, TaskOutcome] = {}
    for task_id, trials in grouped.items():
        scored = [t for t in trials if not t.get("excluded")]
        if not scored:
            reason = next((t.get("exclude_reason") or "" for t in trials), "")
            statuses[task_id] = TaskOutcome(task_id, EXCLUDED, EXCLUDED, reason, reason)
        elif all(str(t.get("verdict")) == PASS for t in scored):
            statuses[task_id] = TaskOutcome(task_id, PASS, PASS)
        else:
            statuses[task_id] = TaskOutcome(task_id, FAIL, FAIL)
    return statuses


def compare_runs(a_dir: str | Path, b_dir: str | Path) -> Comparison:
    a = load_run_side(a_dir)
    b = load_run_side(b_dir)
    comparable, reason, warning = _comparability(a, b)

    rows: list[TaskOutcome] = []
    for task_id in sorted(set(a.tasks) | set(b.tasks)):
        left = a.tasks.get(task_id)
        right = b.tasks.get(task_id)
        rows.append(
            TaskOutcome(
                task_id=task_id,
                a=left.a if left else MISSING,
                b=right.b if right else MISSING,
                a_reason=left.a_reason if left else "not selected in this run",
                b_reason=right.b_reason if right else "not selected in this run",
            )
        )
    return Comparison(
        a=a,
        b=b,
        rows=rows,
        comparable=comparable,
        not_comparable_reason=reason,
        warning=warning,
    )


def _capability_token(side: RunSide) -> str:
    """What this run says about its ceilings: its config, else its recorded key.

    The config is recomputed here rather than trusted from a stored key, so a
    past key scheme (one that also bound the measurement identity) cannot refuse
    two runs that record the same capability config.
    """
    return capability_key(side.capabilities) or side.comparability_key


def _comparability(a: RunSide, b: RunSide) -> tuple[bool, str, str]:
    """Two runs may only be diffed when the same frozen config governed both.

    Returns ``(comparable, refusal_reason, warning)``. The gate is the capability
    config itself, never the model arm or the sealed spec hash; a refusal names
    only the fields that actually differ.
    """
    a_token = _capability_token(a)
    b_token = _capability_token(b)
    if not a_token and not b_token:
        # Symmetric and unprovable: both predate the freeze. Refusing made every
        # bundle already in the repo uncompariable, so pair them with a caveat.
        return True, "", _LEGACY_ASSUMPTION
    if not a_token or not b_token:
        recorded = "B" if a_token else "A"
        return False, f"{_UNKNOWN_CAPABILITIES} (recorded on {recorded} only)", ""
    if a_token == b_token:
        return True, "", ""
    if a.capabilities and b.capabilities:
        diff = ", ".join(
            f"{key}: {a.capabilities.get(key)!r} vs {b.capabilities.get(key)!r}"
            for key in sorted(set(a.capabilities) | set(b.capabilities))
            if a.capabilities.get(key) != b.capabilities.get(key)
        )
        if diff:
            return False, f"different frozen capability config ({diff})", ""
        return False, (
            "different frozen capability config — the recorded capability configs "
            "disagree, but on no field either run spells out"
        ), ""
    return False, (
        "different recorded comparability key — the two runs disagree on the "
        "capability config, but neither records which field differs"
    ), ""


def render_markdown(comparison: Comparison) -> str:
    a, b = comparison.a, comparison.b
    wins = comparison.wins
    paired = comparison.paired
    lines = ["# Run comparison", ""]
    if not comparison.comparable:
        lines += [f"**NOT COMPARABLE** — {comparison.not_comparable_reason}", ""]
    elif comparison.warning:
        lines += [f"> {comparison.warning}", ""]
    lines += [
        f"- **A** `{a.run_id}` · {a.harness} · {a.model} · bundle "
        f"{'OK' if a.bundle_ok else 'FAILED' if a.bundle_ok is False else 'unknown'} · "
        f"{format_spend(a.cost_usd, a.unknown_price_calls, price_known=a.price_known)}",
        f"- **B** `{b.run_id}` · {b.harness} · {b.model} · bundle "
        f"{'OK' if b.bundle_ok else 'FAILED' if b.bundle_ok is False else 'unknown'} · "
        f"{format_spend(b.cost_usd, b.unknown_price_calls, price_known=b.price_known)}",
        "",
        "## Summary",
        "",
    ]
    if comparison.comparable:
        lines.append(
            f"paired tasks: **{len(paired)}** — A wins {wins['A']} · "
            f"B wins {wins['B']} · ties {wins['tie']}"
        )
    else:
        lines.append(
            "no paired tasks, wins, ties, or deltas are produced across "
            "incomparable runs"
        )
    if comparison.unpaired:
        lines.append(f"unpaired (not evidence): {len(comparison.unpaired)} — excluded or not selected")
    if len(paired) <= 1:
        lines.append("")
        lines.append("> Paired n ≤ 1: this is a description, not a significance claim.")
    lines += ["", "## Per task", "", "| task | A | B | winner |", "|---|---|---|---|"]
    for row in comparison.rows:
        winner = row.winner if comparison.comparable else "not comparable"
        lines.append(f"| {row.task_id} | {row.a} | {row.b} | {winner} |")

    unpaired = comparison.unpaired
    if unpaired:
        lines += ["", "## Unpaired (shown, not counted)", ""]
        for row in unpaired:
            detail = []
            if row.a in _UNPAIRED:
                detail.append(f"A {row.a}" + (f": {row.a_reason}" if row.a_reason else ""))
            if row.b in _UNPAIRED:
                detail.append(f"B {row.b}" + (f": {row.b_reason}" if row.b_reason else ""))
            lines.append(f"- `{row.task_id}` — " + "; ".join(detail))

    detail_rows = _per_test_rows(comparison) if comparison.comparable else []
    if detail_rows:
        lines += [
            "",
            "## Per test (from the verifier's own report)",
            "",
            "| test | A | B | |",
            "|---|---|---|---|",
        ]
        for name, a_status, b_status, note in detail_rows:
            lines.append(f"| {name} | {a_status} | {b_status} | {note} |")
    return "\n".join(lines) + "\n"


def _per_test_rows(comparison: Comparison) -> list[tuple[str, str, str, str]]:
    """Where the two runs' per-test verdicts differ — and where both fell short."""
    rows: list[tuple[str, str, str, str]] = []
    shared: list[tuple[str, str, str, str]] = []
    for task_id in sorted(set(comparison.a.tests) & set(comparison.b.tests)):
        a_tests = comparison.a.tests[task_id]
        b_tests = comparison.b.tests[task_id]
        names = sorted(set(a_tests.statuses) | set(b_tests.statuses))
        for name in names:
            a_status = a_tests.statuses.get(name, "—")
            b_status = b_tests.statuses.get(name, "—")
            label = f"{task_id} · {name}"
            if a_status == b_status:
                if a_status != "passed":
                    shared.append((label, a_status, b_status, "both failed"))
                continue
            note = "B improves" if b_status == "passed" else "A improves" if a_status == "passed" else ""
            rows.append((label, a_status, b_status, note))
    return rows + shared


def to_dict(comparison: Comparison) -> dict[str, Any]:
    wins = comparison.wins
    return {
        "comparable": comparison.comparable,
        "not_comparable_reason": comparison.not_comparable_reason,
        "warning": comparison.warning,
        "a": {
            "run_id": comparison.a.run_id,
            "harness": comparison.a.harness,
            "model": comparison.a.model,
            "bundle_ok": comparison.a.bundle_ok,
            "cost_usd": comparison.a.cost_usd,
            "unknown_price_calls": comparison.a.unknown_price_calls,
            "price_known": comparison.a.price_known,
            "capabilities": dict(comparison.a.capabilities),
            "comparability_key": comparison.a.comparability_key,
            "tests": {
                task_id: {"passed": t.passed, "failed": t.failed, "total": t.total}
                for task_id, t in comparison.a.tests.items()
            },
        },
        "b": {
            "run_id": comparison.b.run_id,
            "harness": comparison.b.harness,
            "model": comparison.b.model,
            "bundle_ok": comparison.b.bundle_ok,
            "cost_usd": comparison.b.cost_usd,
            "unknown_price_calls": comparison.b.unknown_price_calls,
            "price_known": comparison.b.price_known,
            "capabilities": dict(comparison.b.capabilities),
            "comparability_key": comparison.b.comparability_key,
            "tests": {
                task_id: {"passed": t.passed, "failed": t.failed, "total": t.total}
                for task_id, t in comparison.b.tests.items()
            },
        },
        "paired": len(comparison.paired),
        "wins": wins,
        "tasks": [
            {"task_id": r.task_id, "a": r.a, "b": r.b,
             "winner": r.winner if comparison.comparable else "not comparable",
             "a_reason": r.a_reason, "b_reason": r.b_reason}
            for r in comparison.rows
        ],
        "per_test": [
            {"test": name, "a": a_status, "b": b_status, "note": note}
            for name, a_status, b_status, note in (
                _per_test_rows(comparison) if comparison.comparable else []
            )
        ],
    }
