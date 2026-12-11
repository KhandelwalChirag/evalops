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

# The capability fields the frozen contract names today. They are used for two
# narrow things only: reading a harness's own `harness_config` keys, and telling
# the reader which contract fields a partial recording leaves out. A recorded
# capability block is never projected onto this tuple (see
# `recorded_capabilities`), so a capability the contract does not name yet is
# still gated.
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
    """A recorded capability block, taken as-is and never projected.

    A benchy manifest, its sealed run block, or an evalops ``config.capabilities``
    block *is* the capability contract. Hashing it whole means a field added
    after this module was written (E1c2's ``budget.applied_steps``) still splits
    the key. Projecting through ``CAPABILITY_FIELDS`` silently dropped such a
    field and paired two runs at different ceilings — the exact defect this gate
    exists to prevent.
    """
    if not isinstance(source, dict):
        return {}
    return json.loads(json.dumps(source))


def harness_capabilities(source: dict[str, Any]) -> dict[str, Any]:
    """Project a harness's own config onto the contract's capability fields.

    Only legitimate for ``config.harness_config``, which carries harness-specific
    keys (``suite``, ``agent_timeout_s``) beside the contract's names. No field
    the harness did not record is filled in: absent stays absent, never a default.
    """
    if not isinstance(source, dict):
        return {}
    recorded = {field: source[field] for field in CAPABILITY_FIELDS if field in source}
    if "timeout_s" not in recorded and "agent_timeout_s" in source:
        recorded["timeout_s"] = source["agent_timeout_s"]
    return recorded


def capability_key(capabilities: dict[str, Any], manifest_content_hash: str = "") -> str:
    """The comparability key over a recorded capability config.

    The manifest content hash joins the key whenever the writer knows it: two
    runs under the same ceilings but a different harness build are not the same
    frozen config either. It is never invented — an evalops run records only the
    bounds it actually had.
    """
    if not capabilities:
        return ""
    payload: dict[str, Any] = {"capabilities": capabilities}
    if manifest_content_hash:
        payload["manifest_content_hash"] = manifest_content_hash
    return hash_json(payload)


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
    # The other half of a benchy cost block: calls whose token usage the
    # upstream never reported make the observed dollars a *lower bound* even
    # when every price is known.
    unknown_usage_calls: int = 0
    usage_known: bool = True
    usd_is_lower_bound: bool = False
    # The frozen capability config (step limit, timeout, tool allowlist,
    # temperature) and the key that binds it to the sealed run. Empty on a run
    # recorded before capability config was frozen.
    capabilities: dict[str, Any] = field(default_factory=dict)
    comparability_key: str = ""
    # The frozen harness content hash, when the writer recorded one. Part of the
    # key: the same ceilings over a different harness build is not one config.
    manifest_content_hash: str = ""
    # The benchy build that executed the run (git sha + version), and whether it
    # is the same build that submitted it. A bundle finalised by other code than
    # the code that submitted the run is not one measurement, whatever its hashes.
    build: dict[str, Any] = field(default_factory=dict)
    build_consistent: Optional[bool] = None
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
    # Usage truth lives only in a benchy cost block; an evalops run records no
    # usage counter, so its absence means "not recorded here", not "unmeasured".
    try:
        unknown_usage = max(0, int(cost.get("unknown_usage_calls") or 0))
    except (TypeError, ValueError):
        unknown_usage = 0
    usage_known = bool(cost.get("usage_known", unknown_usage == 0)) and unknown_usage == 0
    usd_is_lower_bound = bool(cost.get("usd_is_lower_bound")) or not usage_known
    capabilities = _recorded_capabilities_of(data, config)
    sealed_run = data.get("run")
    if not isinstance(sealed_run, dict):
        sealed_run = {}
    sealed_build = sealed_run.get("build")
    if not isinstance(sealed_build, dict):
        sealed_build = {}
    build = config.get("build")
    if not isinstance(build, dict) or not build:
        build = sealed_build.get("executed") or {}
    if not isinstance(build, dict):
        build = {}
    build_consistent = config.get("build_consistent")
    if build_consistent is None:
        build_consistent = sealed_build.get("consistent")
    side = RunSide(
        run_id=data.get("run_id") or directory.name,
        harness=config.get("harness", "unknown"),
        model=config.get("model", "unknown"),
        bundle_ok=data.get("bundle_ok"),
        cost_usd=float(summary.get("cost_usd") or cost.get("evaluated_usd") or 0.0),
        unknown_price_calls=unknown,
        price_known=price_known,
        unknown_usage_calls=unknown_usage,
        usage_known=usage_known,
        usd_is_lower_bound=usd_is_lower_bound,
        capabilities=capabilities,
        comparability_key=_comparability_key_of(data, config),
        manifest_content_hash=_manifest_content_hash_of(data, config),
        build=build if isinstance(build, dict) else {},
        build_consistent=build_consistent,
    )
    side.tasks = _task_statuses(results)
    side.tests = load_test_results(directory)
    return side


def _recorded_capabilities_of(data: dict[str, Any], config: dict[str, Any]) -> dict[str, Any]:
    """The capability config this run recorded, from wherever its writer put it.

    A benchy bundle records the resolved contract under ``config``/``sealed``; an
    evalops report records ``config.capabilities`` (already projected when it was
    written) and only the bounds it knew in ``config.harness_config``. A contract
    block is taken whole — never projected — so a capability this module predates
    still splits the gate. Only ``harness_config``, which carries harness-specific
    keys, is projected onto the contract's names.
    """
    sealed = data.get("sealed")
    candidates: list[tuple[Any, bool]] = [
        (data.get("capabilities"), False),
        (config.get("capabilities"), False),
        (sealed.get("capabilities") if isinstance(sealed, dict) else None, False),
        (config.get("harness_config"), True),
    ]
    for candidate, from_harness_config in candidates:
        if not isinstance(candidate, dict):
            continue
        recorded = (
            harness_capabilities(candidate)
            if from_harness_config
            else recorded_capabilities(candidate)
        )
        if recorded:
            return recorded
    return {}


def _manifest_content_hash_of(data: dict[str, Any], config: dict[str, Any]) -> str:
    """The frozen harness content hash, or "" when the run recorded none.

    Only a harness-content digest counts. A report's top-level ``manifest_digest``
    is the *evidence bundle* digest (it covers the results artifact), so two runs
    of the same harness would never share it; binding it would re-brick compare.
    """
    sealed = data.get("sealed")
    candidates = [
        config.get("manifest_content_hash"),
        data.get("manifest_content_hash"),
        sealed.get("manifest_content_hash") if isinstance(sealed, dict) else "",
    ]
    for value in candidates:
        if isinstance(value, str) and value:
            return value
    return ""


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


def _capability_differences(
    a: dict[str, Any], b: dict[str, Any], prefix: str = ""
) -> list[str]:
    """Where two recorded capability blocks disagree, named as fields.

    Only fields *both* sides recorded can be accused: a field one side never
    recorded is missing data, not a proven difference. Nested blocks (E1c2's
    ``budget``) are named by path, so the reason says ``budget.applied_steps``.
    """
    diffs: list[str] = []
    for key in sorted(set(a) & set(b)):
        left, right = a[key], b[key]
        if left == right:
            continue
        label = f"{prefix}{key}"
        if isinstance(left, dict) and isinstance(right, dict):
            nested = _capability_differences(left, right, f"{label}.")
            diffs.extend(nested or [f"{label}: {left!r} vs {right!r}"])
        else:
            diffs.append(f"{label}: {left!r} vs {right!r}")
    return diffs


def _harness_content_reason(a: RunSide, b: RunSide) -> str:
    return (
        "different harness content (manifest "
        f"{a.manifest_content_hash[:12]} vs {b.manifest_content_hash[:12]}) — "
        "the same ceilings over a different frozen harness build is not one "
        "measurement config"
    )


def _difference_reason(a: RunSide, b: RunSide) -> str:
    """Build the refusal from the data, never from a generic sentence.

    Capability fields that differ are named as fields; a manifest-content
    difference is named as harness content. Nothing that is identical on both
    sides is ever mentioned.
    """
    parts: list[str] = []
    cap_diffs = _capability_differences(a.capabilities, b.capabilities)
    if cap_diffs:
        parts.append(
            "different frozen capability config (" + ", ".join(cap_diffs) + ")"
        )
    if (
        a.manifest_content_hash
        and b.manifest_content_hash
        and a.manifest_content_hash != b.manifest_content_hash
    ):
        parts.append(_harness_content_reason(a, b))
    return " — ".join(parts)


def _opaque_key_reason(a: RunSide, b: RunSide) -> str:
    """A key disagrees but at least one side recorded no fields to name."""
    absent = [
        side for side, run in (("A", a), ("B", b)) if not run.capabilities
    ]
    who = " and ".join(absent)
    verb = "records" if len(absent) == 1 else "record"
    return (
        f"different recorded comparability key — {who} {verb} no capability "
        "fields, only a key, so the differing capability cannot be named; "
        "re-run it to record the capability config"
    )


def _partial_recording_warning(a: RunSide, b: RunSide) -> str:
    """Name the fields the comparison has to assume are identical.

    A writer that records only some of the contract (evalops' ``harness_config``)
    makes the same assumption as a legacy run; it must be just as visible. The
    coverage is measured on the union of recorded keys, not just the contract's
    names, so a capability the contract does not name yet is named too when one
    side records it and the other does not.
    """
    a_keys, b_keys = set(a.capabilities), set(b.capabilities)
    notes: list[str] = []
    shared_missing = [
        field for field in CAPABILITY_FIELDS if field not in a_keys and field not in b_keys
    ]
    missing_on_a = sorted(b_keys - a_keys)
    missing_on_b = sorted(a_keys - b_keys)
    if shared_missing:
        notes.append("neither run records " + ", ".join(shared_missing))
    if missing_on_a:
        notes.append("A does not record " + ", ".join(missing_on_a))
    if missing_on_b:
        notes.append("B does not record " + ", ".join(missing_on_b))
    if not a.manifest_content_hash or not b.manifest_content_hash:
        sides = [
            side
            for side, run in (("A", a), ("B", b))
            if not run.manifest_content_hash
        ]
        notes.append(
            "the harness content hash is not recorded on " + " or ".join(sides)
        )
    if not notes:
        return ""
    return (
        "capability config is only partly recorded (" + "; ".join(notes) + "); "
        "this comparison assumes those capabilities were identical"
    )


def _build_reason(a: RunSide, b: RunSide) -> str:
    """Refuse a comparison across builds, or a bundle that mixes two of them.

    A bundle that records ``build_consistent: false`` was submitted by one build
    and finalised by another: its own number is already a mixed-code result, so
    pairing it with anything is a category error. Across two bundles, a different
    commit is two different code versions; a dirty tree names no version at all.
    """
    for side, run in (("A", a), ("B", b)):
        if run.build_consistent is False:
            return (
                f"run {side} records a bundle finalised by a different build than "
                "the one that submitted it — a mixed-code measurement is not one "
                "number, whatever its evidence hashes say"
            )
    a_commit = str(a.build.get("commit") or "")
    b_commit = str(b.build.get("commit") or "")
    if a_commit and b_commit and a_commit != b_commit:
        return (
            f"different benchy build (A {a_commit[:12]} vs B {b_commit[:12]}) — "
            "two code versions are not one measurement config"
        )
    a_dirty = a.build.get("dirty") is True
    b_dirty = b.build.get("dirty") is True
    if a_dirty != b_dirty and (a_commit or b_commit):
        return (
            "one side ran from a dirty tree, whose commit does not describe the "
            "code it executed — the two runs cannot be shown to be one build"
        )
    return ""


def _comparability(a: RunSide, b: RunSide) -> tuple[bool, str, str]:
    """Two runs may only be diffed when the same frozen config governed both.

    Returns ``(comparable, refusal_reason, warning)``. The gate is the recorded
    capability config and the harness content hash, never the model arm or the
    sealed spec hash. A refusal names only the fields that actually differ; a
    comparison allowed on partial data says which fields it is assuming.
    """
    build_reason = _build_reason(a, b)
    if build_reason:
        return False, build_reason, ""
    a_records = bool(a.capabilities or a.comparability_key)
    b_records = bool(b.capabilities or b.comparability_key)
    if not a_records and not b_records:
        # Symmetric and unprovable: both predate the freeze. Refusing made every
        # bundle already in the repo uncompariable, so pair them with a caveat —
        # unless the harness content itself is known and differs.
        if (
            a.manifest_content_hash
            and b.manifest_content_hash
            and a.manifest_content_hash != b.manifest_content_hash
        ):
            return False, _harness_content_reason(a, b), ""
        return True, "", _LEGACY_ASSUMPTION
    if not a_records or not b_records:
        recorded = "A" if a_records else "B"
        return False, f"{_UNKNOWN_CAPABILITIES} (recorded on {recorded} only)", ""
    reason = _difference_reason(a, b)
    if reason:
        return False, reason, ""
    # No field both sides spell out disagrees, and the harness content (where
    # both recorded it) agrees. An opaque key can still disagree when one side
    # records no fields at all: refuse rather than assume what it cannot see.
    if (
        (not a.capabilities or not b.capabilities)
        and a.comparability_key
        and b.comparability_key
        and a.comparability_key != b.comparability_key
    ):
        return False, _opaque_key_reason(a, b), ""
    return True, "", _partial_recording_warning(a, b)


def _spend_text(side: RunSide) -> str:
    """This run's spend, with both halves of cost truth (price *and* usage)."""
    return format_spend(
        side.cost_usd,
        side.unknown_price_calls,
        price_known=side.price_known,
        unknown_usage_calls=side.unknown_usage_calls,
        usd_is_lower_bound=side.usd_is_lower_bound,
    )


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
        + _spend_text(a),
        f"- **B** `{b.run_id}` · {b.harness} · {b.model} · bundle "
        f"{'OK' if b.bundle_ok else 'FAILED' if b.bundle_ok is False else 'unknown'} · "
        + _spend_text(b),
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
            "unknown_usage_calls": comparison.a.unknown_usage_calls,
            "usage_known": comparison.a.usage_known,
            "usd_is_lower_bound": comparison.a.usd_is_lower_bound,
            "price_known": comparison.a.price_known,
            "capabilities": dict(comparison.a.capabilities),
            "comparability_key": comparison.a.comparability_key,
            "manifest_content_hash": comparison.a.manifest_content_hash,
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
            "unknown_usage_calls": comparison.b.unknown_usage_calls,
            "usage_known": comparison.b.usage_known,
            "usd_is_lower_bound": comparison.b.usd_is_lower_bound,
            "price_known": comparison.b.price_known,
            "capabilities": dict(comparison.b.capabilities),
            "comparability_key": comparison.b.comparability_key,
            "manifest_content_hash": comparison.b.manifest_content_hash,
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
