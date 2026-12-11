"""`benchy` command-line interface.

Lifecycle commands drive the HTTP API. `demo`, `verify`, `init`, `worker`,
`dashboard`, and `doctor` work locally without a running API. Machine-readable
output is available on every command that returns data; exit codes are stable.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path
from typing import Any, Optional

from benchy import __version__, build_info
from benchy.benchmarks import ensure_builtins, register_local_suite, register_terminal_bench
from benchy.config import Settings
from benchy.context import AppContext
from benchy.costing import display_cost, normalize_status
from benchy.demo import run_demo, wait_for_run
from benchy.doctor import run_doctor
from benchy.errors import BenchyError, HandoffBlocked
from benchy.hashing import canonical_json
from benchy.launch import dashboard_source, dashboard_url
from benchy.report import EvidenceService
from benchy.states import RunStatus
from benchy.suites import SuiteNotFound, list_suites, load_suite, validate_manifest_file

EXIT_OK = 0
EXIT_FAILED_MEASUREMENT = 1
EXIT_USAGE = 2
EXIT_INFRA = 3
EXIT_DEGRADED = 4  # API reachable but not reporting status=ok
EXIT_BLOCKED = 4  # handoff refused: the printed verdict is BLOCKED/UNSUPPORTED


def _print(value: Any, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True, default=str))
    elif isinstance(value, str):
        print(value)
    else:
        print(json.dumps(value, indent=2, sort_keys=True, default=str))


def _print_fields(fields: dict[str, Any]) -> None:
    """``label<10} value`` lines: the human default for a short record command.

    ``_print`` dumps JSON for any non-``str`` value in *both* branches, so a
    command that hands it a dict has no human default at all. These commands
    print a few named fields instead, and keep the exact document behind
    ``--json``.
    """
    for label, value in fields.items():
        print(f"{label:<10} {value}")


class ApiError(RuntimeError):
    def __init__(self, status: int, payload: Any):
        self.status = status
        self.payload = payload
        super().__init__(str(payload))


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url.rstrip("/")

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        idempotency_key: str = "",
        accept: str = "application/json",
        text: bool = False,
    ) -> Any:
        url = self.base_url + "/api/v1" + path
        data = canonical_json(body).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json", "Accept": accept}
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        request = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                raw = response.read().decode("utf-8")
                if text:
                    return raw
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"detail": raw}
            raise ApiError(exc.code, payload) from exc
        except urllib.error.URLError as exc:
            raise ApiError(0, {"detail": f"API unreachable at {self.base_url}: {exc.reason}"}) from exc

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def get_text(self, path: str) -> str:
        """Fetch a plain-text response (Markdown, HTML) without JSON parsing."""
        return self.request(
            "GET",
            path,
            accept="text/markdown, text/html, text/plain, application/json",
            text=True,
        )

    def post(self, path: str, body: Any = None, *, key: str = "") -> Any:
        return self.request("POST", path, body if body is not None else {}, idempotency_key=key)


def _client(args: argparse.Namespace) -> ApiClient:
    return ApiClient(args.url or os.environ.get("BENCHY_URL", "http://127.0.0.1:8787"))


def _local_context(args: argparse.Namespace, *, worker: bool = False) -> AppContext:
    home = getattr(args, "home", None)
    settings = Settings.load(home)
    return AppContext.create(settings, start_worker=worker)


def _run_exit(run: dict[str, Any], report: Optional[dict[str, Any]] = None) -> int:
    if run.get("status") != RunStatus.COMPLETED.value:
        return EXIT_FAILED_MEASUREMENT
    totals = run.get("totals") or {}
    if totals.get("failed") or totals.get("excluded"):
        return EXIT_FAILED_MEASUREMENT
    if report:
        denominator = report.get("denominator") or {}
        integrity = report.get("integrity") or {}
        if denominator.get("failed") or denominator.get("excluded"):
            return EXIT_FAILED_MEASUREMENT
        if integrity.get("unknown_prices_are_known_zero"):
            return EXIT_FAILED_MEASUREMENT
        if not integrity.get("all_terminal_trials_have_evidence", False):
            return EXIT_FAILED_MEASUREMENT
    return EXIT_OK


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    settings = Settings.load(args.home)
    context = AppContext.create(settings)
    try:
        builtins = ensure_builtins(context.store, settings, context.project.project_id)
        payload = {
            "home": str(settings.home),
            "database": str(settings.db_path),
            "project_id": context.project.project_id,
            "runtime": context.groups.driver,
            "isolated": context.groups.isolated,
            "benchmarks": [b.benchmark_version_id for b in builtins["benchmarks"]],
            "endpoint": builtins["endpoint"].endpoint_id,
            "next": ["benchy demo", "benchy up", "benchy --help"],
        }
        if args.json:
            _print(payload, True)
        else:
            print("Benchy is initialised.\n")
            print(f"  home       {settings.home}")
            print(f"  database   {settings.db_path}")
            print(f"  project    {context.project.project_id}")
            print(f"  runtime    {context.groups.driver}" + (" (isolated)" if context.groups.isolated else " (local process)"))
            print(f"  benchmarks {', '.join(payload['benchmarks'])}")
            print("\nNext: run `benchy demo` for the full acceptance scenario, or `benchy up` for the web app.")
        return EXIT_OK
    finally:
        context.close()


def cmd_dashboard(args: argparse.Namespace) -> int:
    settings = Settings.load(args.home, ensure=False)
    url = dashboard_url(settings)
    payload = {
        "url": url,
        "source": dashboard_source(settings),
        "public_url": bool((settings.public_url or "").strip()),
    }
    if args.json:
        _print(payload, True)
    else:
        print(f"Dashboard: {url}")
    if args.open:
        _open_dashboard(url)
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    settings = Settings.load(args.home, ensure=False)
    payload = run_doctor(settings)
    if args.json:
        _print(payload, True)
    else:
        print("Benchy doctor\n")
        for check in payload["checks"].values():
            print(f"[{check['status']:<4}] {check['name']:<14} {check['detail']}")
        if not payload["ok"]:
            print()
            print("Required checks failed; fix them before starting an isolated scored run.")
    return EXIT_OK if payload["ok"] else EXIT_FAILED_MEASUREMENT


def _open_dashboard(url: str) -> bool:
    try:
        opened = webbrowser.open(url)
    except Exception:  # noqa: BLE001 - opening a browser is best-effort
        opened = False
    if not opened:
        print(f"Could not open a browser automatically; open {url}", file=sys.stderr)
    return bool(opened)


def cmd_up(args: argparse.Namespace) -> int:
    import uvicorn

    from benchy.api import create_app

    settings = Settings.load(args.home)
    host = args.host or settings.host
    port = args.port or settings.port
    # One home is executed by one worker: a second `benchy up` used to start
    # against the same ~/.benchy and revoke the first one's live leases as
    # "worker restarted" (LEASE_LOST, t_84f3c7ef). Claim the home before the
    # port is bound so the refusal is one named line, not a lifespan traceback.
    context = AppContext.create(settings)
    try:
        context.worker.claim_home()
    except BenchyError as exc:
        print(f"error: {exc.detail}", file=sys.stderr)
        context.close()
        return EXIT_INFRA
    app = create_app(settings, context=context, start_worker=True)
    url = dashboard_url(settings, host=host, port=port)
    print(f"Benchy {__version__} starting at {url}", flush=True)
    print(f"Dashboard: {url}", flush=True)
    print(f"Runtime: {app.state.context.groups.driver} · database: {settings.db_path}", flush=True)
    print("Press Ctrl-C to stop.", flush=True)
    if args.open:
        _open_dashboard(url)
    try:
        uvicorn.run(app, host=host, port=port, log_level=args.log_level)
    finally:
        context.close()
    return EXIT_OK


def cmd_worker(args: argparse.Namespace) -> int:
    context = _local_context(args, worker=True)
    print(f"Benchy worker {context.worker.holder_id} on {context.groups.driver}; Ctrl-C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    finally:
        context.close()
    return EXIT_OK


def cmd_demo(args: argparse.Namespace) -> int:
    context = _local_context(args, worker=True)
    try:
        if args.json:
            run = run_demo(context, timeout_s=args.timeout)
            report = context.store.get_report(run.run_id)
            bundle = (run.recovery or {}).get("bundle") or {}
            _print(
                {
                    "run_id": run.run_id,
                    "status": run.status.value,
                    "report_ready": bool(report["json"]),
                    "bundle": bundle,
                    "report": report["json"],
                    "verify": context.evidence.verify_bundle(bundle.get("path", "")).to_dict()
                    if bundle.get("path")
                    else None,
                },
                True,
            )
        else:
            print("Benchy demo: fixture repo → onboarding gates → 2 tasks → planted OOM → evidence\n")
            run = run_demo(context, timeout_s=args.timeout)
            print(f"run       {run.run_id}")
            print(f"status    {run.status.value}")
            print(f"runtime   {context.groups.driver}")
            report = context.store.get_report(run.run_id)
            summary = report["json"] or {}
            denominator = summary.get("denominator", {})
            print(
                f"score     {denominator.get('passed', 0)}/{denominator.get('scored', 0)} scored "
                f"({denominator.get('excluded', 0)} excluded)"
            )
            cost = summary.get("cost", {})
            print(f"cost      {cost.get('display', 'unknown')} · {cost.get('calls', 0)} calls "
                  f"· {cost.get('unknown_price_calls', 0)} unknown-price")
            print(f"bundle    {(run.recovery or {}).get('bundle', {}).get('path', 'missing')}")
            print("")
            print(report["md"])
        report = context.store.get_report(run.run_id)
        bundle = (run.recovery or {}).get("bundle") or {}
        verification_ok = False
        if bundle.get("path"):
            verification_ok = context.evidence.verify_bundle(bundle["path"]).ok
        if not verification_ok:
            print("evidence verification FAILED", file=sys.stderr)
            return EXIT_FAILED_MEASUREMENT
        return _run_exit(run.to_dict(), report["json"])
    finally:
        context.close()


def cmd_clean(args: argparse.Namespace) -> int:
    from benchy.retention import (
        RetentionOptions,
        RetentionService,
        default_docker_inventory,
        parse_duration,
        summarize,
    )
    from benchy.store import Store

    settings = Settings.load(args.home, ensure=False)
    selected = {
        "runs": args.runs,
        "artifacts": args.artifacts,
        "images": args.images,
        "containers": args.containers,
    }
    if not any(selected.values()):
        selected = {name: True for name in selected}
    try:
        older_than_s = parse_duration(args.older_than)
    except ValueError as exc:
        print(f"clean: {exc}", file=sys.stderr)
        return EXIT_USAGE
    options = RetentionOptions(
        dry_run=bool(args.dry_run),
        older_than_s=older_than_s,
        keep_last=max(0, int(args.keep_last)),
        **selected,
    )
    store = Store(settings) if settings.db_path.is_file() else None
    service = RetentionService(settings, store, docker=default_docker_inventory())
    try:
        plan = service.plan(options)
        if not args.dry_run and not args.yes:
            if not sys.stdin.isatty():
                print(summarize(plan))
                print(
                    "\nrefusing to delete without confirmation: re-run with --yes "
                    "(or use --dry-run to inspect)",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            print(summarize(plan))
            answer = input("\nDelete these items? [y/N] ")
            if answer.strip().lower() not in {"y", "yes"}:
                print("aborted; nothing was deleted")
                return EXIT_OK
        if not args.dry_run:
            plan = service.apply(plan)
    finally:
        if store is not None:
            store.close()
    if args.json:
        _print(plan, True)
    else:
        print(summarize(plan))
    return EXIT_OK if plan.get("ok") else EXIT_INFRA


def cmd_verify(args: argparse.Namespace) -> int:
    settings = Settings.load(args.home)
    # Verification is local and does not read the original run database.
    service = EvidenceService(settings, None, None)
    result = service.verify_bundle(args.bundle, check_secrets=not args.no_secret_scan)
    if args.json:
        _print(result.to_dict(), True)
    else:
        if result.ok:
            print(f"OK  {args.bundle}")
            print(f"    artifacts checked: {result.artifacts_checked}")
            print(f"    manifest digest:   {(result.manifest or {}).get('digest', '')}")
        else:
            print(f"FAILED  {args.bundle}", file=sys.stderr)
            for error in result.errors:
                print(f"  - {error}", file=sys.stderr)
        for warning in result.warnings:
            print(f"  warning: {warning}", file=sys.stderr)
    return EXIT_OK if result.ok else EXIT_FAILED_MEASUREMENT


def cmd_run_start(args: argparse.Namespace) -> int:
    client = _client(args)
    models = [item.strip() for item in args.model.split(",") if item.strip()]
    tasks = [item.strip() for item in args.tasks.split(",") if item.strip()]
    body = {
        "harness_manifest_id": args.harness,
        "benchmark_version_id": args.benchmark,
        "arms": [{"benchmark_version_id": args.benchmark, "model_ids": models}],
        "task_ids": tasks,
        "trials_per_task": args.trials,
        "budget": {
            "max_usd": args.max_usd,
            "max_prompt_tokens": args.max_prompt_tokens,
            "max_completion_tokens": args.max_completion_tokens,
            "max_wall_clock_s": args.max_seconds,
        },
        "concurrency": {"max_trials": args.concurrency, "max_per_node": args.concurrency},
        "retries": {"max_infra": 2, "max_verifier": 1},
        "verification": {"repeats": args.repeats},
        "metadata": json.loads(args.metadata) if args.metadata else {},
    }
    if getattr(args, "trial_timeout", None):
        body["budget"]["trial_timeout_s"] = int(args.trial_timeout)
    key = args.idempotency_key or f"cli-{time.time_ns()}"
    created = client.post("/runs", body, key=key)
    run_id = created["run_id"]
    planned = client.post(f"/runs/{run_id}:plan", {}, key=f"plan-{run_id}")
    if not planned["plan"]["budget_ok"]:
        print("plan is over budget:", "; ".join(planned["plan"]["warnings"]), file=sys.stderr)
        return EXIT_USAGE
    started = client.post(f"/runs/{run_id}:start", {"reason": "CLI start"}, key=f"start-{run_id}")
    disk = (started.get("disk") or {}) if isinstance(started, dict) else {}
    if disk.get("level") == "warn" and not args.json:
        print(f"warning: {disk.get('message')}", file=sys.stderr)
    if args.json and not args.wait:
        _print(started, True)
        return EXIT_OK
    if not args.json:
        print(f"run {started['run_id']} {started['status']}")
    for warning in (started.get("recovery") or {}).get("preflight_warnings") or []:
        print(f"warning: preflight: {warning}", file=sys.stderr)
    if not args.wait:
        print(f"watch: benchy run watch {started['run_id']}")
        return EXIT_OK
    return _wait_and_report(client, started["run_id"], args)


def _wait_and_report(client: ApiClient, run_id: str, args: argparse.Namespace) -> int:
    last = 0
    deadline = time.time() + args.timeout
    while time.time() < deadline:
        events = client.get(f"/runs/{run_id}/events?after_seq={last}&limit=200")
        for event in events.get("items", []):
            last = event["seq"]
            if event["kind"] in {"trial.state", "trial.result", "action.succeeded", "run.finished",
                                 "budget.killed", "verifier.unstable"}:
                # With --json, stdout must stay a single parseable document.
                print(_event_line(event), file=sys.stderr if args.json else sys.stdout)
        run = client.get(f"/runs/{run_id}")
        if run["status"] in {"COMPLETED", "FAILED", "CANCELLED"}:
            break
        time.sleep(0.75)
    run = client.get(f"/runs/{run_id}")
    report = None
    try:
        report = client.get(f"/runs/{run_id}/report?format=json")
    except ApiError:
        report = None
    verification = None
    if args.verify:
        verification = client.post(f"/runs/{run_id}:verify", {})
    if args.json:
        payload: dict[str, Any] = {"run": run, "report": report}
        if verification is not None:
            payload["verify"] = verification
        _print(payload, True)
    else:
        totals = run.get("totals", {})
        display = totals.get("cost_display") or display_cost(
            totals.get("cost_usd", 0.0),
            totals.get("cost_status", "UNKNOWN"),
        )
        print(f"\n{run['status']}  passed={totals.get('passed')} failed={totals.get('failed')} "
              f"excluded={totals.get('excluded')} cost={display}")
        if report:
            print(client.get_text(f"/runs/{run_id}/report?format=md"))
        if verification is not None:
            print(f"evidence: {'OK' if verification['ok'] else 'FAILED'} {verification['path']}")
    if verification is not None and not verification["ok"]:
        return EXIT_FAILED_MEASUREMENT
    return _run_exit(run, report)


def _event_line(event: dict[str, Any]) -> str:
    stamp = time.strftime("%H:%M:%S", time.localtime(event.get("ts", time.time())))
    kind = event.get("kind")
    data = event.get("data") or {}
    trial = event.get("trial_id") or ""
    if kind == "trial.state":
        return f"{stamp}  {trial}  {data.get('from')} → {data.get('to')}"
    if kind == "trial.result":
        return f"{stamp}  {trial}  verdict={data.get('verdict')} class={data.get('failure_class')}"
    if kind == "action.succeeded":
        return f"{stamp}  action {data.get('type')}: {str(data.get('reason'))[:120]}"
    if kind == "verifier.unstable":
        return f"{stamp}  {trial}  VERIFIER_UNSTABLE {data.get('confidence')}"
    if kind == "budget.killed":
        return f"{stamp}  {trial}  budget killed: {str(data.get('reason'))[:120]}"
    if kind == "run.finished":
        return f"{stamp}  run finished: {data.get('status')}"
    return f"{stamp}  {kind} {trial}"


def cmd_run_watch(args: argparse.Namespace) -> int:
    client = _client(args)
    return _wait_and_report(
        client,
        args.run_id,
        argparse.Namespace(json=args.json, timeout=args.timeout, verify=False),
    )


def cmd_run_preflight(args: argparse.Namespace) -> int:
    client = _client(args)
    models = [item.strip() for item in args.model.split(",") if item.strip()]
    tasks = [item.strip() for item in (args.tasks or "").split(",") if item.strip()]
    body = {
        "benchmark_version_id": args.benchmark,
        "arms": [{"benchmark_version_id": args.benchmark, "model_ids": models}],
        "task_ids": tasks,
        "trials_per_task": args.trials,
        "budget": {
            "max_usd": args.max_usd,
            "max_prompt_tokens": args.max_prompt_tokens,
            "max_completion_tokens": args.max_completion_tokens,
        },
    }
    data = client.post("/runs:preflight", body, key=f"preflight-{time.time_ns()}")
    if args.json:
        _print(data, True)
        return EXIT_OK

    def _scope(scope: dict[str, Any]) -> list[str]:
        tokens = scope.get("tokens") or {}
        models_text = ", ".join(item["model_id"] for item in scope.get("models") or [])
        lines = [
            f"{scope.get('scope', 'scope'):<8}{scope.get('task_count', 0)} tasks · "
            f"{scope.get('trials', 0)} trials · {scope.get('calls', 0)} calls · {models_text}",
        ]
        status = normalize_status(scope.get("cost_status"))
        if status == "UNKNOWN":
            cost_text = "unknown"
            unknown = [
                item["model_id"]
                for item in scope.get("models") or []
                if normalize_status(item.get("cost_status")) == "UNKNOWN"
            ]
            cost_text += f" (unpriced: {', '.join(unknown) or 'model'})"
        else:
            cost_text = display_cost(scope.get("cost_usd"), status)
            rng = scope.get("cost_range_usd")
            if rng:
                cost_text += f" (range ${float(rng['low']):.4f}–${float(rng['high']):.4f})"
        lines.append(
            f"        cost {cost_text} · tokens {tokens.get('prompt_tokens', 0)} prompt / "
            f"{tokens.get('completion_tokens', 0)} completion"
        )
        budget = scope.get("budget") or {}
        usd = (
            "no USD cap"
            if budget.get("max_usd") is None
            else f"USD cap ${float(budget['max_usd']):.4f}"
        )
        cap_note = (
            "not enforceable for unpriced calls; token caps are the hard limit"
            if not budget.get("usd_cap_enforceable", True)
            else budget.get("note", "")
        )
        lines.append(
            f"        budget {usd} · prompt {budget.get('prompt_tokens', 0)}/"
            f"{budget.get('max_prompt_tokens', 0)} · completion "
            f"{budget.get('completion_tokens', 0)}/{budget.get('max_completion_tokens', 0)}"
            + (f" · {cap_note}" if cap_note else "")
        )
        lines.append(f"        confidence {scope.get('confidence', 'low')} · basis {scope.get('basis_counts')}")
        return lines

    print("Cost preflight — estimate with ranges, not a quote")
    print(f"benchmark {data.get('benchmark_version_id')} · confidence {data.get('confidence')}")
    for scope in (data.get("full"), data.get("subset")):
        if scope:
            for line in _scope(scope):
                print(line)
    for note in data.get("notes") or []:
        print(f"note    {note}")
    return EXIT_OK


def cmd_run_list(args: argparse.Namespace) -> int:
    client = _client(args)
    query = urllib.parse.urlencode(
        {k: v for k, v in {"status": (args.status or "").upper(), "limit": args.limit}.items() if v}
    )
    data = client.get(f"/runs?{query}")
    if args.json:
        _print(data, True)
    else:
        for run in data["items"]:
            totals = run.get("totals", {})
            display = totals.get("cost_display") or display_cost(
                totals.get("cost_usd", 0.0),
                totals.get("cost_status", "UNKNOWN"),
            )
            print(
                f"{run['run_id']}  {run['status']:<10}  "
                f"{totals.get('passed', 0)}/{totals.get('scored', 0)}  "
                f"excluded={totals.get('excluded', 0)}  {display}  "
                f"{run.get('harness', {}).get('name', '') if run.get('harness') else ''}"
            )
    return EXIT_OK


def _run_events_path(run_id: str, home: Optional[str]) -> str:
    """Where this run's event log lives locally, if it lives here at all.

    The CLI may be pointed at a remote ``--url``, so an absent local file is not
    an error: the caller falls back to naming the command that streams it.
    """
    try:
        settings = Settings.load(home, ensure=False)
    except Exception:  # noqa: BLE001 - a summary must never fail on path lookup
        return ""
    candidate = settings.runs_dir / run_id / "events.jsonl"
    return str(candidate) if candidate.is_file() else ""


def _print_run_summary(payload: dict[str, Any], home: Optional[str] = None) -> None:
    """A short, human-readable view of one run and where its evidence sits.

    The denominator comes from the sealed report when the run has finished; an
    unfinished run says so instead of showing a score it does not have yet.
    """
    run_id = str(payload.get("run_id") or "")
    summary = payload.get("summary") or {}
    denominator = summary.get("denominator") or {}
    totals = payload.get("totals") or {}
    bundle = payload.get("bundle") or {}
    print(f"{'run':<10} {run_id}")
    print(f"{'status':<10} {payload.get('status')}")
    benchmark = payload.get("benchmark") or {}
    if benchmark:
        print(
            f"{'benchmark':<10} {benchmark.get('benchmark_id')} {benchmark.get('version')}"
            f" · {benchmark.get('task_count')} tasks · {benchmark.get('verifier_mode')}"
        )
    harness = payload.get("harness") or {}
    if harness:
        print(f"{'harness':<10} {harness.get('name')} {harness.get('version')}")
    models = ", ".join(
        str(model.get("model_id") or "") for model in payload.get("models") or []
    )
    if models:
        print(f"{'model':<10} {models}")
    if denominator:
        print(
            f"{'score':<10} {denominator.get('passed', 0)}/{denominator.get('scored', 0)} scored"
            f" · {denominator.get('excluded', 0)} excluded"
            f" · {denominator.get('score_display')}"
        )
    else:
        print(
            f"{'score':<10} not sealed yet · {totals.get('passed', 0)}/{totals.get('scored', 0)}"
            f" scored · {totals.get('excluded', 0)} excluded"
        )
    cost_display = totals.get("cost_display") or display_cost(
        float(totals.get("cost_usd") or 0.0), str(totals.get("cost_status") or "UNKNOWN")
    )
    print(f"{'cost':<10} {cost_display} · {totals.get('calls', 0)} calls")
    if bundle.get("path"):
        verified = "verified" if bundle.get("verified") else "NOT VERIFIED"
        print(f"{'bundle':<10} {bundle['path']} · {verified}")
    else:
        print(f"{'bundle':<10} not sealed yet")
    if bundle.get("digest"):
        print(f"{'digest':<10} {bundle['digest']}")
    for error in bundle.get("errors") or []:
        print(f"{'evidence':<10} {error}")
    report_ready = "ready" if payload.get("report_ready") else "not ready"
    print(f"{'report':<10} {report_ready} · benchy run report {run_id} --format md")
    events = _run_events_path(run_id, home)
    print(f"{'events':<10} {events or f'benchy run watch {run_id}'}")


def cmd_run_show(args: argparse.Namespace) -> int:
    client = _client(args)
    payload = client.get(f"/runs/{args.run_id}")
    if args.json:
        _print(payload, True)
    else:
        _print_run_summary(payload, getattr(args, "home", None))
    return EXIT_OK


def cmd_run_report(args: argparse.Namespace) -> int:
    client = _client(args)
    path = Path(args.out) if args.out else None
    try:
        if path:
            # Write exactly what the API returned for every format, including
            # Markdown and HTML, so `--out` is byte-for-byte reproducible.
            content = client.get_text(f"/runs/{args.run_id}/report?format={args.format}")
            path.write_text(content, encoding="utf-8", newline="")
            print(str(path))
            return EXIT_OK
        if args.format == "json":
            _print(client.get(f"/runs/{args.run_id}/report?format=json"), True)
            return EXIT_OK
        sys.stdout.write(client.get_text(f"/runs/{args.run_id}/report?format={args.format}"))
    except ApiError as exc:
        print(exc.payload.get("detail", str(exc)), file=sys.stderr)
        return EXIT_FAILED_MEASUREMENT
    return EXIT_OK


def _print_verify_summary(result: dict[str, Any]) -> None:
    """The evidence verdict as a line or two; the verifier document is ``--json``.

    ``ok=False`` is a failed measurement, so the errors travel with the verdict
    instead of hiding behind a flag.
    """
    verdict = "OK" if result.get("ok") else "FAILED"
    checked = result.get("artifacts_checked")
    tail = f" · {checked} artifacts" if checked else ""
    _print_fields(
        {
            "run": result.get("run_id"),
            "evidence": f"{verdict} {result.get('path') or ''}{tail}",
        }
    )
    for error in result.get("errors") or []:
        print(f"{'error':<10} {error}")
    for warning in result.get("warnings") or []:
        print(f"{'warning':<10} {warning}")


def cmd_run_verify(args: argparse.Namespace) -> int:
    client = _client(args)
    result = client.post(f"/runs/{args.run_id}:verify", {})
    if args.json:
        _print(result, True)
    else:
        _print_verify_summary(result)
    return EXIT_OK if result["ok"] else EXIT_FAILED_MEASUREMENT


def _print_lifecycle_summary(
    action: str, data: dict[str, Any], *, trial_id: str = ""
) -> None:
    """One lifecycle answer: what was asked, on which run, and where it landed."""
    fields: dict[str, Any] = {
        "action": action,
        "run": data.get("run_id"),
        "status": data.get("status"),
    }
    if trial_id:
        fields["trial"] = trial_id
    _print_fields(fields)


def cmd_run_lifecycle(args: argparse.Namespace) -> int:
    client = _client(args)
    action = args.lifecycle
    body = {"reason": args.reason}
    if action == "pause":
        data = client.post(f"/runs/{args.run_id}:pause", body, key=f"pause-{args.run_id}")
    elif action == "resume":
        data = client.post(f"/runs/{args.run_id}:resume", body, key=f"resume-{args.run_id}")
    elif action == "cancel":
        data = client.post(f"/runs/{args.run_id}:cancel", body, key=f"cancel-{args.run_id}")
    elif action == "retry":
        if not args.trial_id:
            print("--trial-id is required for retry", file=sys.stderr)
            return EXIT_USAGE
        data = client.post(
            f"/runs/{args.run_id}:retry-trial",
            {"trial_id": args.trial_id, "reason": args.reason},
            key=f"retry-{args.run_id}-{args.trial_id}",
        )
    else:
        print(f"unknown lifecycle action: {action}", file=sys.stderr)
        return EXIT_USAGE
    if args.json:
        _print(data, True)
    else:
        _print_lifecycle_summary(action, data, trial_id=args.trial_id or "")
    return EXIT_OK


def cmd_ci(args: argparse.Namespace) -> int:
    client = _client(args)
    run = client.get(f"/runs/{args.run_id}")
    report = client.get(f"/runs/{args.run_id}/report?format=json")
    verify = client.post(f"/runs/{args.run_id}:verify", {})
    ok = _run_exit(run, report) == EXIT_OK and verify["ok"]
    if args.json:
        _print({"ok": ok, "run": run, "report": report, "verify": verify}, True)
    else:
        print(f"{'PASS' if ok else 'FAIL'}  {args.run_id}")
        print(f"  status={run['status']} passed={report['denominator']['passed']} "
              f"failed={report['denominator']['failed']} excluded={report['denominator']['excluded']}")
        print(f"  evidence={'verified' if verify['ok'] else 'FAILED'}")
    return EXIT_OK if ok else EXIT_FAILED_MEASUREMENT


def cmd_harness_scan(args: argparse.Namespace) -> int:
    context = _local_context(args)
    try:
        source = context.onboarding.resolve_source(
            project_id=context.project.project_id,
            repo_url=args.repo,
            commit=args.commit,
            subdir=args.subdir,
        )
        agent, harness = context.onboarding.start_scan(
            source_id=source.source_id,
            benchmark_family=args.family,
            assistant=args.assistant,
            assistant_options={
                key: value
                for key, value in {
                    "command": args.assistant_command,
                    "model": args.assistant_model,
                    "base_url": args.assistant_base_url,
                    "pinned_version": args.assistant_version,
                    "home": args.assistant_home,
                    "timeout_s": args.assistant_timeout or None,
                }.items()
                if value not in (None, "")
            },
        )
        frozen = None
        if harness.status.value == "gated" and args.freeze:
            harness = context.onboarding.freeze(harness.manifest_id)
        payload = {
            "source": source.to_dict(),
            "agent_run_id": agent.agent_run_id,
            "harness": harness.to_dict(),
            "gates": (harness.gate_report or {}).get("checks", []),
            "frozen": harness.status.value == "frozen",
        }
        if args.json:
            _print(payload, True)
        else:
            print(f"harness   {harness.manifest_id} ({harness.status.value})")
            print(f"source    {source.repo_url} @ {source.commit}")
            print(f"confidence {harness.confidence:.0%}")
            for check in (harness.gate_report or {}).get("checks", []):
                print(f"  [{check.get('status'):>4}] {check.get('id')}: {str(check.get('detail'))[:120]}")
            for item in harness.unresolved:
                print(f"  ? {item}")
            if harness.unsupported_reason:
                print(f"UNSUPPORTED: {harness.unsupported_reason}")
            print("\n" + harness.report_md)
        return EXIT_OK if harness.status.value in {"gated", "frozen"} else EXIT_FAILED_MEASUREMENT
    finally:
        context.close()


def cmd_harness_list(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.get("/harnesses")
    if args.json:
        _print(data, True)
    else:
        for harness in data["items"]:
            print(f"{harness['manifest_id']}  {harness['status']:<10}  {harness['name']}  "
                  f"{harness['content_hash'][:12]}")
    return EXIT_OK


def _print_harness_summary(data: dict[str, Any]) -> None:
    """One harness as a few lines: identity, source, gate verdict, and blockers."""
    _print_fields(
        {
            "harness": f"{data.get('manifest_id')} {data.get('status')}",
            "name": f"{data.get('name')} {data.get('version')}",
            "hash": data.get("content_hash"),
            "confidence": f"{float(data.get('confidence') or 0.0):.0%}",
        }
    )
    source = data.get("source") or {}
    if source:
        print(f"{'source':<10} {source.get('repo_url')} @ {source.get('commit')}")
    checks = data.get("gates") or (data.get("gate_report") or {}).get("checks") or []
    if checks:
        passed = sum(1 for check in checks if check.get("status") == "pass")
        print(f"{'gates':<10} {passed}/{len(checks)} passed")
    for check in checks:
        if check.get("status") != "pass":
            print(
                f"{'gate':<10} [{check.get('status')}] {check.get('id')}: "
                f"{str(check.get('detail') or '')[:120]}"
            )
    for item in data.get("unresolved") or []:
        print(f"{'unresolved':<10} {item}")
    if data.get("unsupported_reason"):
        print(f"{'unsupported':<10} {data['unsupported_reason']}")


def cmd_harness_show(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.get(f"/harnesses/{args.harness_id}")
    if args.json:
        _print(data, True)
    else:
        _print_harness_summary(data)
    return EXIT_OK


def cmd_harness_freeze(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.post(
        f"/harnesses/{args.harness_id}:freeze",
        {"reason": args.reason},
        key=f"freeze-{args.harness_id}",
    )
    if args.json:
        _print(data, True)
    else:
        _print_harness_summary(data)
    return EXIT_OK if data["status"] == "frozen" else EXIT_FAILED_MEASUREMENT


def cmd_benchmarks_list(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.get("/benchmarks")
    if args.json:
        _print(data, True)
    else:
        for item in data["items"]:
            for version in item["versions"]:
                print(f"{version['benchmark_version_id']}  {item['benchmark']['name']}@{version['version']}  "
                      f"{version['verifier_mode']}  {version['task_count']} tasks  "
                      f"health={version['health']}  license={item['benchmark']['license']}")
    return EXIT_OK


def _print_benchmark_summary(data: dict[str, Any]) -> None:
    """One registered benchmark version: what it is and what it contains."""
    benchmark = data.get("benchmark") or {}
    version = data.get("version") or {}
    _print_fields(
        {
            "benchmark": version.get("benchmark_version_id"),
            "name": f"{benchmark.get('name')}@{version.get('version')}",
            "verifier": version.get("verifier_mode"),
            "tasks": f"{version.get('task_count')} tasks",
            "health": version.get("health"),
            "license": benchmark.get("license"),
        }
    )


def cmd_benchmarks_register(args: argparse.Namespace) -> int:
    client = _client(args)
    body = {
        "name": args.name,
        "source": args.source,
        "license": args.license,
        "verifier_mode": args.verifier_mode,
        "version": args.version,
        "terminal_bench": args.terminal_bench,
        "task_dirs": args.task_dir or [],
    }
    if args.image_cache:
        body["image_cache"] = args.image_cache
    if args.image_visibility:
        body["image_visibility"] = args.image_visibility
    if args.image_namespace:
        body["image_namespace"] = args.image_namespace
    data = client.post("/benchmarks:register", body, key=f"register-{args.name}")
    if args.json:
        _print(data, True)
    else:
        _print_benchmark_summary(data)
    return EXIT_OK


def cmd_benchmarks_health(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.post(
        f"/benchmarks/{urllib.parse.quote(args.benchmark_id)}/versions/"
        f"{urllib.parse.quote(args.version)}:health?repeats={int(args.repeats)}",
        {},
        key=f"health-{args.benchmark_id}-{args.version}",
    )
    if args.json:
        _print(data, True)
    else:
        print(f"benchmark {data['benchmark_version_id']}: {data['health']}")
        for task in data["tasks"]:
            print(f"  [{task['status']:>7}] {task['task_id']}: {task['detail']}")
    return EXIT_OK if data["health"] == "healthy" else EXIT_FAILED_MEASUREMENT


def cmd_models_list(args: argparse.Namespace) -> int:
    client = _client(args)
    query = f"?provider={urllib.parse.quote(args.provider)}" if args.provider else ""
    data = client.get(f"/models{query}")
    if args.json:
        _print(data, True)
    else:
        for model in data["items"]:
            status = normalize_status(
                model.get("cost_status"),
                default="KNOWN" if model.get("price_known") else "UNKNOWN",
            )
            print(f"{model['ref']:<42}  {model['model_id']:<32}  cost={status:<10} "
                  f"{'tools' if model['tools'] else ''}  {model['pricing_source']}")
    return EXIT_OK


def _print_probe_summary(data: dict[str, Any]) -> None:
    """An endpoint probe: did it answer, and which models did it list."""
    _print_fields(
        {
            "endpoint": data.get("endpoint_id"),
            "probe": "ok" if data.get("ok") else "failed",
        }
    )
    models = data.get("models") or []
    if models:
        print(f"{'models':<10} {len(models)}: {', '.join(str(model) for model in models)}")
    if data.get("error"):
        print(f"{'error':<10} {data['error']}")


def cmd_models_probe(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.post("/models:probe", {"endpoint_id": args.endpoint_id})
    if args.json:
        _print(data, True)
    else:
        _print_probe_summary(data)
    return EXIT_OK if data.get("ok") else EXIT_FAILED_MEASUREMENT


def _stdin_key(args: argparse.Namespace) -> str:
    if not getattr(args, "api_key_stdin", False):
        return ""
    value = sys.stdin.readline().strip()
    if not value:
        raise ValueError("no key was read from stdin")
    return value


def cmd_models_test_connection(args: argparse.Namespace) -> int:
    client = _client(args)
    body: dict[str, Any] = {
        "provider": args.provider or "",
        "model_id": args.model_id or "",
        "base_url": args.base_url or "",
        "api_key_env": args.api_key_env or "",
        "timeout_s": float(args.timeout or 10.0),
    }
    if args.endpoint_id:
        body["endpoint_id"] = args.endpoint_id
    try:
        body["api_key"] = _stdin_key(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    data = client.post("/models:test-connection", body)
    if args.json:
        _print(data, True)
    else:
        print(f"{data.get('title') or data.get('status')}: {data.get('detail') or ''}".rstrip())
        if data.get("action"):
            print(f"next: {data['action']}")
        key = data.get("key") or {}
        print(
            "key: "
            + (
                f"source={key.get('source')} present={bool(key.get('present'))}"
                if key.get("source") not in {None, "", "none"}
                else "not configured (unauthenticated probe)"
            )
        )
        if data.get("failure_class"):
            print(f"classified: {data['failure_class']}")
    return EXIT_OK if data.get("ok") else EXIT_FAILED_MEASUREMENT


def cmd_models_rotate_key(args: argparse.Namespace) -> int:
    client = _client(args)
    body: dict[str, Any] = {
        "api_key_env": args.api_key_env or "",
        "api_key_ref": args.api_key_ref or "",
        "reason": args.reason or "cli key rotation",
    }
    try:
        body["api_key"] = _stdin_key(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    data = client.request(
        "POST",
        f"/endpoints/{urllib.parse.quote(args.endpoint_id)}:rotate-key",
        body,
        idempotency_key=args.idempotency_key or "",
    )
    if args.json:
        _print(data, True)
    else:
        print(
            f"key reference {'changed' if data.get('changed') else 'unchanged'} · "
            f"source={data.get('key_source')} present={bool(data.get('key_present'))}"
        )
        for warning in data.get("warnings") or []:
            print(f"  warning: {warning}")
    return EXIT_OK


def cmd_models_delete_key(args: argparse.Namespace) -> int:
    client = _client(args)
    query = urllib.parse.urlencode({"reason": args.reason or "cli key delete"})
    data = client.request(
        "DELETE",
        f"/endpoints/{urllib.parse.quote(args.endpoint_id)}/key?{query}",
        None,
        idempotency_key=args.idempotency_key or "",
    )
    if args.json:
        _print(data, True)
    else:
        if data.get("already_absent"):
            print("no stored key reference; nothing to delete")
        else:
            print(
                "key reference deleted"
                + (" (managed file removed)" if data.get("file_removed") else "")
            )
        for warning in data.get("warnings") or []:
            print(f"  warning: {warning}")
    return EXIT_OK


def cmd_models_preflight(args: argparse.Namespace) -> int:
    client = _client(args)
    body: dict[str, Any] = {
        "model_ref": args.model_ref,
        "task_count": int(args.tasks or 0),
    }
    if args.full_run is not None:
        body["full_run"] = bool(args.full_run)
    data = client.post("/models:preflight", body)
    if args.json:
        _print(data, True)
    else:
        print(f"verdict   {data['verdict'].upper()}  {data['reason']}")
        for check in data.get("checks") or []:
            status = str(check.get("status") or "").upper()
            print(f"  [{status:>7}] {check.get('name')}: {check.get('detail')}")
        latency = data.get("latency") or {}
        if latency.get("measured"):
            print(
                f"  latency   TTFT {latency.get('ttft_ms')} ms · "
                f"{latency.get('tokens_per_second')} tok/s · "
                f"{latency.get('completion_tokens')} completion token(s)"
            )
        pricing = data.get("pricing") or {}
        if pricing.get("free_tier") is not None:
            print(f"  pricing   free_tier={pricing.get('free_tier')} "
                  f"source={pricing.get('source')}")
        if data.get("failure_class"):
            print(f"  failure   {data['failure_class']}")
    return EXIT_OK if data.get("verdict") in {"pass", "warn"} else EXIT_FAILED_MEASUREMENT


def _print_endpoint_summary(data: dict[str, Any]) -> None:
    """A registered endpoint: where it points, whose key it uses, and its models."""
    _print_fields(
        {
            "endpoint": data.get("endpoint_id"),
            "provider": data.get("provider"),
            "label": data.get("label"),
            "base_url": data.get("base_url"),
            "key": (
                f"source={data.get('key_source')} present={bool(data.get('key_present'))}"
                f" required={bool(data.get('key_required'))}"
            ),
        }
    )
    models = [str(model.get("model_id")) for model in data.get("models") or []]
    if models:
        print(f"{'models':<10} {', '.join(models)}")


def cmd_models_endpoint(args: argparse.Namespace) -> int:
    client = _client(args)
    body = {
        "provider": args.provider,
        "base_url": args.base_url,
        "label": args.label,
        "api_key_env": args.api_key_env,
        "api_key_ref": args.api_key_ref,
        "model_id": args.model,
        "pricing": json.loads(args.pricing) if args.pricing else {},
    }
    data = client.post("/endpoints", body, key=f"endpoint-{args.label}")
    if args.json:
        _print(data, True)
    else:
        _print_endpoint_summary(data)
    return EXIT_OK


def cmd_agents_list(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.get("/agents/runs")
    if args.json:
        _print(data, True)
    else:
        for agent in data["items"]:
            print(f"{agent['agent_run_id']}  {agent['status']:<18} {agent['kind']:<12} "
                  f"steps={len(agent['steps'])}  {agent['error'][:80]}")
    return EXIT_OK


def _print_settings_summary(data: dict[str, Any]) -> None:
    """Where this server keeps its state and what it will run, not the whole document."""
    key_store = data.get("key_store") or {}
    telemetry = data.get("telemetry") or {}
    _print_fields(
        {
            "runtime": (
                f"{data.get('runtime')} · setting={data.get('runtime_setting')}"
                f" · isolated={data.get('isolated')}"
            ),
            "workers": (
                f"max_workers={data.get('max_workers')}"
                f" · lease_ttl_s={data.get('lease_ttl_s')}"
            ),
            "home": data.get("home"),
            "db": data.get("db"),
            "runs": data.get("runs_dir"),
            "project": data.get("project_id"),
            "worker": "running" if data.get("worker_running") else "not running",
            "key_store": (
                f"available={bool(key_store.get('available'))}"
                f" · backend={key_store.get('backend')}"
            ),
            "telemetry": telemetry.get("exporter") if telemetry.get("enabled") else "off",
        }
    )


def cmd_settings(args: argparse.Namespace) -> int:
    client = _client(args)
    data = client.get("/settings")
    if args.json:
        _print(data, True)
    else:
        _print_settings_summary(data)
    return EXIT_OK


def cmd_health(args: argparse.Namespace) -> int:
    """Check the API, with an exit code automation can trust.

    ``0`` only when the API answered and reported ``status=ok``; ``3`` when it
    is unreachable; ``4`` when it answers but is unhealthy (an HTTP error or a
    non-ok status). The watchdog gates restarts on this code, so a failure must
    never look healthy. With ``--json`` exactly one parseable object is printed,
    including the failure case.

    The default is one line naming the status and the URL that answered (a
    failure keeps its one `API error (<http status>): <detail>` line on stderr).
    Health is not machine-only: the watchdog reads the exit code and always
    passes ``--json``, so a human gets the verdict instead of a dumped document.
    """
    client = _client(args)
    try:
        data = client.get("/health")
    except ApiError as exc:
        detail = str(exc.payload.get("detail", exc.payload))
        payload = {
            "ok": False,
            "status": "unreachable" if exc.status == 0 else "error",
            "http_status": exc.status,
            "url": client.base_url,
            "detail": detail,
        }
        if args.json:
            _print(payload, True)
        else:
            print(f"API error ({exc.status}): {detail}", file=sys.stderr)
        # 3 = nothing answered; 4 = it answered, but not healthily.
        return EXIT_INFRA if exc.status == 0 else EXIT_DEGRADED
    payload = dict(data) if isinstance(data, dict) else {"data": data}
    payload["ok"] = payload.get("status") == "ok"
    if args.json:
        _print(payload, True)
    else:
        print(f"{'status':<10} {payload.get('status')} · {client.base_url}")
    return EXIT_OK if payload["ok"] else EXIT_DEGRADED


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


def _providers_nodes_list(args: argparse.Namespace) -> int:
    from benchy.providers_cli import cmd_nodes_list

    return cmd_nodes_list(args)


def _providers_nodes_drain(args: argparse.Namespace) -> int:
    from benchy.providers_cli import cmd_nodes_drain

    return cmd_nodes_drain(args)


def _providers_nodes_preempt(args: argparse.Namespace) -> int:
    from benchy.providers_cli import cmd_nodes_preempt

    return cmd_nodes_preempt(args)


def _providers_autoscale_status(args: argparse.Namespace) -> int:
    from benchy.providers_cli import cmd_autoscale_status

    return cmd_autoscale_status(args)


def _providers_autoscale_tick(args: argparse.Namespace) -> int:
    from benchy.providers_cli import cmd_autoscale_tick

    return cmd_autoscale_tick(args)


def _parse_arm_spec(value: str) -> dict[str, Any]:
    """Parse ``BMV:model1[,model2,...]`` splitting on the first colon only."""
    bmv, sep, models = value.partition(":")
    if not sep or not bmv.strip():
        raise ValueError(
            "--arm expects BENCHMARK_VERSION_ID:model[,model...] "
            f"(split on the first colon): {value!r}"
        )
    refs = [ref.strip() for ref in models.split(",") if ref.strip()]
    if not refs:
        raise ValueError(
            f"--arm names no model: {value!r}; expected "
            "BENCHMARK_VERSION_ID:model[,model...]"
        )
    return {"benchmark_version_id": bmv.strip(), "model_ids": refs}


def _parse_arm_specs(values: list[str] | None) -> list[dict[str, Any]]:
    return [_parse_arm_spec(value) for value in (values or [])]


def _print_handoff_verdict(verdict: dict[str, Any], as_json: bool) -> None:
    if as_json:
        _print(verdict, True)
        return
    print(f"status     {verdict.get('status')}")
    print(
        f"harness    {verdict.get('manifest_id')} "
        f"{verdict.get('harness_status')}"
    )
    for gate in verdict.get("failing_gates") or []:
        required = "  required" if gate.get("required") else ""
        print(f"gate       {gate.get('name')}  {gate.get('status')}{required}")
    print(f"diagnosis  {verdict.get('diagnosis')}")
    print(f"next       {verdict.get('next_step')}")
    artifact = verdict.get("artifact") or {}
    if artifact:
        print(f"artifact   {artifact.get('path')}  sha256={artifact.get('sha256')}")


def _print_handoff_run_summary(payload: dict[str, Any]) -> None:
    """One handoff evaluation: the run(s) it produced and where their evidence sits.

    Cost always renders through ``cost_display`` so an unknown price never reads
    as ``$0.00``, and a field the payload does not carry is not printed: a run
    with no totals shows no denominator.
    """
    harness = payload.get("harness") or {}
    print(f"{'harness':<10} {harness.get('manifest_id')} {harness.get('status')}")
    if "arms" in payload:
        arms = payload["arms"]
        failed = sum(1 for arm in arms if arm.get("verify") == "FAIL")
        print(f"{'arms':<10} {len(arms)} · verify ok={len(arms) - failed} failed={failed}")
        for arm in arms:
            line = (
                f"{'arm':<10} {arm.get('benchmark_version_id')}  {arm.get('model_ref')}  "
                f"run={arm.get('run_id')}  status={arm.get('status')}"
                f"  verify={arm.get('verify')}"
            )
            arm_totals = arm.get("totals") or {}
            if arm_totals:
                display = arm_totals.get("cost_display") or display_cost(
                    float(arm_totals.get("cost_usd") or 0.0),
                    str(arm_totals.get("cost_status") or "UNKNOWN"),
                )
                line += f"  {display}"
            print(line)
        return
    run = payload.get("run") or {}
    totals = run.get("totals") or {}
    fields: dict[str, Any] = {"run": f"{run.get('run_id')} status={run.get('status')}"}
    if "scored" in totals:
        fields["score"] = (
            f"{totals.get('passed', 0)}/{totals['scored']} scored"
            f" · {totals.get('excluded', 0)} excluded"
        )
    if totals:
        display = totals.get("cost_display") or display_cost(
            float(totals.get("cost_usd") or 0.0), str(totals.get("cost_status") or "UNKNOWN")
        )
        fields["cost"] = f"{display} · {totals.get('calls', 0)} calls"
    _print_fields(fields)
    verification = payload.get("verification")
    if verification is not None:
        errors = verification.get("errors") or []
        print(
            f"{'bundle':<10} ok={verification.get('ok')}"
            f" errors={', '.join(str(error) for error in errors) or 'none'}"
        )
    if payload.get("verify"):
        print(
            f"{'verify':<10} {payload['verify']}"
            f"  digest={(payload.get('bundle_digest') or '')[:12]}"
        )


def cmd_handoff_evaluate(args: argparse.Namespace) -> int:
    """Evaluate a repo. Exit codes: 0 ok, 1 failed measurement, 2 usage, 4 blocked."""

    context = _local_context(args)
    try:
        models = [m.strip() for m in args.model.split(",") if m.strip()]
        if args.arm and models:
            print("error: pass --arm or --model, not both", file=sys.stderr)
            return EXIT_USAGE
        if not args.arm and not models:
            print(
                "error: a real model ref is required: pass --arm "
                "BENCHMARK_VERSION_ID:model[,model...] or --model "
                "model[,model...] (fixture-model is never a default)",
                file=sys.stderr,
            )
            return EXIT_USAGE
        try:
            arms = _parse_arm_specs(args.arm)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return EXIT_USAGE
        handoff = context.handoff()
        try:
            payload = handoff.evaluate(
                repo_url=args.repo,
                commit=args.commit,
                subdir=args.subdir,
                benchmark_version_id=args.benchmark,
                task_ids=[t.strip() for t in args.tasks.split(",") if t.strip()] if args.tasks else [],
                model_refs=models,
                arms=arms,
                benchmark_family=args.family,
                freeze=not args.no_freeze,
                trials_per_task=args.trials,
                verification_repeats=args.repeats,
                wait=not args.no_wait,
                timeout_s=args.timeout,
            )
        except HandoffBlocked as exc:
            # A refusal is a verdict, not a crash: print it and exit 4.
            _print_handoff_verdict(exc.verdict, args.json)
            return EXIT_BLOCKED
        if args.json:
            _print(payload, True)
        else:
            _print_handoff_run_summary(payload)
        if "arms" in payload:
            completed = all(arm["status"] == "COMPLETED" for arm in payload["arms"])
            return (
                EXIT_OK
                if payload["verify"] in {"OK", "PENDING"} and completed
                else EXIT_FAILED_MEASUREMENT
            )
        run = payload["run"]
        if args.json:
            return EXIT_OK
        return EXIT_OK if run["status"] == "COMPLETED" else EXIT_FAILED_MEASUREMENT
    finally:
        context.close()


def _print_checkpoints_summary(payload: dict[str, Any]) -> None:
    """A run's restorable captures, or one trial's restore preview.

    The per-capture line is the one ``docs/RECOVERY.md`` records for
    ``benchy handoff checkpoints <run_id>``; ``--json`` keeps the whole document.
    """
    if "checkpoints" in payload:
        _print_fields(
            {
                "run": payload.get("run_id"),
                "status": payload.get("status"),
                "trials": payload.get("trial_count"),
                "captures": len(payload.get("checkpoints") or []),
            }
        )
        for item in payload.get("checkpoints") or []:
            print(f"{item['checkpoint_id']}  trial={item['trial_id']}  kind={item['kind']}")
        return
    checkpoint = payload.get("checkpoint") or {}
    _print_fields(
        {
            "checkpoint": checkpoint.get("checkpoint_id"),
            "trial": checkpoint.get("trial_id"),
            "kind": checkpoint.get("kind"),
            "restorable": payload.get("restorable"),
        }
    )
    if payload.get("restored_count") is not None:
        print(f"{'restored':<10} {payload['restored_count']} file(s)")
    validation = payload.get("validation") or {}
    if validation.get("reason"):
        print(f"{'why':<10} {validation['reason']}")
    if payload.get("restore_error"):
        print(f"{'error':<10} {payload['restore_error']}")


def cmd_handoff_checkpoints(args: argparse.Namespace) -> int:
    context = _local_context(args)
    try:
        handoff = context.handoff()
        if args.trial_id:
            payload = handoff.restore_preview(args.run_id, args.trial_id)
        else:
            payload = handoff.checkpoints_for_run(args.run_id)
        if args.json:
            _print(payload, True)
        else:
            _print_checkpoints_summary(payload)
        return EXIT_OK if payload.get("restorable", True) is not False else EXIT_FAILED_MEASUREMENT
    finally:
        context.close()


def cmd_handoff_repair(args: argparse.Namespace) -> int:
    context = _local_context(args)
    try:
        payload = context.handoff().repair_run(args.run_id, auto=not args.manual)
        if args.json:
            _print(payload, True)
        else:
            _print_fields(
                {
                    "run": payload.get("run_id"),
                    "executed": len(payload.get("executed") or []),
                    "escalated": len(payload.get("escalated") or []),
                }
            )
            for row in (payload.get("executed") or []) + (payload.get("escalated") or []):
                print(f"  {row['type']:<22} {row['status']} {row.get('action_id','')}")
        return EXIT_OK
    finally:
        context.close()


class _VersionAction(argparse.Action):
    """``--version`` that resolves the build identity only when it is asked for.

    Eagerly formatting the string would run git on every CLI start — ``benchy
    up`` included — to print a flag nobody passed.
    """

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, **kwargs):
        super().__init__(
            option_strings=option_strings,
            dest=dest,
            default=default,
            nargs=0,
            **kwargs,
        )

    def __call__(self, parser, namespace, values, option_string=None):
        # argparse's own version action prints to stdout and exits 0; keep that
        # contract (`--version` is piped and grepped). `parser.exit(message=…)`
        # would go to stderr instead.
        parser._print_message(
            f"benchy {__version__} ({build_info.short_identity()})\n", sys.stdout
        )
        parser.exit(0)


def cmd_suites_list(args: argparse.Namespace) -> int:
    rows = list_suites()
    if args.json:
        _print(rows, True)
        return EXIT_OK
    for row in rows:
        state = "valid" if row["valid"] else f"INVALID ({len(row['errors'])} violation(s))"
        print(f"{row['name']}  {row['version']}  {row['counted']} counted  {state}")
    return EXIT_OK


def cmd_suites_show(args: argparse.Namespace) -> int:
    try:
        suite = load_suite(args.name)
    except SuiteNotFound as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    payload = suite.summary()
    if args.json:
        _print(payload, True)
        return EXIT_OK
    print(
        f"{payload['name']} {payload['version']} "
        f"({payload['counted']} counted, {len(payload['excluded'])} excluded)"
    )
    print(payload["description"])
    for task_id in payload["task_ids"]:
        entry = payload["health"].get(task_id)
        status = (
            str(entry.get("status") or "unmeasured") if isinstance(entry, dict) else "unmeasured"
        )
        print(f"  {task_id:<22} {status}")
    return EXIT_OK


def cmd_suites_validate(args: argparse.Namespace) -> int:
    try:
        suite = load_suite(args.name)
    except SuiteNotFound as exc:
        if args.json:
            _print({"suite": args.name, "path": "", "ok": False, "errors": [str(exc)]}, True)
        else:
            print(str(exc), file=sys.stderr)
        return EXIT_USAGE
    errors = validate_manifest_file(suite.manifest_path)
    ok = not errors
    if args.json:
        _print(
            {"suite": suite.name, "path": str(suite.manifest_path), "ok": ok, "errors": errors},
            True,
        )
    elif ok:
        print(f"OK {suite.name}: {suite.counted} counted task(s), {len(suite.excluded)} excluded")
    else:
        print(f"INVALID {suite.name}: {len(errors)} violation(s)")
        for error in errors:
            print(f"  {error}")
    return EXIT_OK if ok else EXIT_FAILED_MEASUREMENT


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="benchy", description=__doc__)
    parser.add_argument(
        "--version",
        action=_VersionAction,
        # Name the code, not just the release: an install that cannot say which
        # commit it runs is the gap this surfaced from (t_de977a4d).
        help="print the version and the commit this build was made from",
    )
    sub = parser.add_subparsers(dest="command")

    def common(p: argparse.ArgumentParser, *, needs_api: bool = True) -> None:
        p.add_argument("--json", action="store_true", help="machine-readable JSON output")
        p.add_argument("--home", default=None, help="BENCHY_HOME override (local commands)")
        if needs_api:
            p.add_argument("--url", default=None, help="API base URL (default http://127.0.0.1:8787)")

    # up / worker / demo / init / verify
    p = sub.add_parser("up", help="start the API, worker, and web app")
    p.add_argument("--host", default=None)
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--home", default=None)
    p.add_argument("--open", action="store_true", help="open the browser")
    p.add_argument("--log-level", default="info")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("worker", help="run a durable worker process")
    common(p, needs_api=False)
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("init", help="create local state and built-in fixtures")
    common(p, needs_api=False)
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("demo", help="run the full acceptance demo")
    common(p, needs_api=False)
    p.add_argument("--timeout", type=float, default=180.0)
    p.set_defaults(func=cmd_demo)

    p = sub.add_parser("verify", help="verify an evidence bundle without the API")
    p.add_argument("bundle")
    p.add_argument("--home", default=None)
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-secret-scan", action="store_true")
    p.set_defaults(func=cmd_verify)

    p = sub.add_parser(
        "health",
        help="check the API (exit 0 ok, 3 unreachable, 4 degraded)",
    )
    common(p)
    p.set_defaults(func=cmd_health)

    p = sub.add_parser("dashboard", help="print the live dashboard URL")
    common(p, needs_api=False)
    p.add_argument("--open", action="store_true", help="open the dashboard in a browser")
    p.set_defaults(func=cmd_dashboard)

    p = sub.add_parser("doctor", help="check first-run prerequisites")
    common(p, needs_api=False)
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser(
        "clean",
        help="remove stale runs, artifacts, and benchy-owned Docker objects",
    )
    p.add_argument("--home", default=None)
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="show exactly what would be removed; makes no changes (default: delete)",
    )
    p.add_argument("--runs", action="store_true", help="sweep stale runs and run directories")
    p.add_argument(
        "--artifacts", action="store_true", help="sweep unreferenced artifact blobs and tmp files"
    )
    p.add_argument(
        "--images", action="store_true", help="remove stale benchy-harness-* and benchy-git-* images"
    )
    p.add_argument(
        "--containers", action="store_true", help="remove stopped benchy-managed containers"
    )
    p.add_argument(
        "--older-than",
        default="30d",
        help="only items older than this duration (for example 12h, 7d, 2w)",
    )
    p.add_argument(
        "--keep-last",
        type=int,
        default=10,
        help="always keep the newest N runs/containers/images (default: 10; 0 = none)",
    )
    p.add_argument("--yes", action="store_true", help="confirm deletion without prompting")
    p.set_defaults(func=cmd_clean)

    # run
    run_parser = sub.add_parser("run", help="run lifecycle")
    run_sub = run_parser.add_subparsers(required=True)
    p = run_sub.add_parser("start", help="create, plan, and start a run")
    common(p)
    p.add_argument("--harness", required=True)
    p.add_argument("--benchmark", required=True)
    p.add_argument("--tasks", required=True, help="comma-separated task ids")
    p.add_argument("--model", required=True, help="comma-separated model references")
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--repeats", type=int, default=2)
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--max-usd", type=float, default=5.0)
    p.add_argument("--max-prompt-tokens", type=int, default=2_000_000)
    p.add_argument("--max-completion-tokens", type=int, default=200_000)
    p.add_argument("--max-seconds", type=int, default=3600)
    p.add_argument(
        "--trial-timeout",
        type=int,
        default=0,
        help=(
            "per-trial timeout override in seconds (still clamped by "
            "--max-seconds and the runtime ceiling; 0 = task/manifest)"
        ),
    )
    p.add_argument("--metadata", default="", help="JSON metadata (fault injection for fixtures)")
    p.add_argument("--idempotency-key", default="")
    p.add_argument("--wait", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--timeout", type=float, default=900.0)
    p.set_defaults(func=cmd_run_start)

    p = run_sub.add_parser("preflight", help="estimate full vs subset cost before starting")
    common(p)
    p.add_argument("--benchmark", required=True)
    p.add_argument("--model", required=True, help="comma-separated model references")
    p.add_argument("--tasks", default="", help="comma-separated subset task ids (default: full)")
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--max-usd", type=float, default=5.0)
    p.add_argument("--max-prompt-tokens", type=int, default=2_000_000)
    p.add_argument("--max-completion-tokens", type=int, default=200_000)
    p.set_defaults(func=cmd_run_preflight)

    p = run_sub.add_parser("watch", help="watch a run")
    common(p)
    p.add_argument("run_id")
    p.add_argument("--timeout", type=float, default=3600.0)
    p.set_defaults(func=cmd_run_watch)

    p = run_sub.add_parser("list", help="list runs")
    common(p)
    p.add_argument("--status", default="")
    p.add_argument("--limit", type=int, default=50)
    p.set_defaults(func=cmd_run_list)

    p = run_sub.add_parser("show", help="show a run")
    common(p)
    p.add_argument("run_id")
    p.set_defaults(func=cmd_run_show)

    p = run_sub.add_parser("report", help="print or save a run report")
    common(p)
    p.add_argument("run_id")
    p.add_argument("--format", choices=["md", "json", "html"], default="md")
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_run_report)

    p = run_sub.add_parser("verify", help="verify a run's evidence bundle")
    common(p)
    p.add_argument("run_id")
    p.set_defaults(func=cmd_run_verify)

    for lifecycle in ("pause", "resume", "cancel"):
        p = run_sub.add_parser(lifecycle, help=f"{lifecycle} a run")
        common(p)
        p.add_argument("run_id")
        p.add_argument("--reason", default=f"{lifecycle} from CLI")
        p.set_defaults(func=cmd_run_lifecycle, lifecycle=lifecycle, trial_id=None)

    p = run_sub.add_parser("retry", help="retry one terminal trial")
    common(p)
    p.add_argument("run_id")
    p.add_argument("--trial-id", required=True)
    p.add_argument("--reason", default="retry from CLI")
    p.set_defaults(func=cmd_run_lifecycle, lifecycle="retry")

    p = sub.add_parser("ci", help="strict CI gate for a completed run")
    common(p)
    p.add_argument("run_id")
    p.set_defaults(func=cmd_ci)

    # harness
    harness = sub.add_parser("harness", help="harness onboarding")
    h_sub = harness.add_subparsers(required=True)
    p = h_sub.add_parser("scan", help="clone, scan, propose, and gate a repo")
    common(p, needs_api=False)
    p.add_argument("--repo", required=True, help="HTTPS repo URL or fixture://demo-harness")
    p.add_argument("--commit", default="")
    p.add_argument("--subdir", default=".")
    p.add_argument("--family", default="terminal-bench")
    p.add_argument(
        "--assistant",
        default=os.environ.get("BENCHY_SETUP_ASSISTANT", "deterministic"),
        choices=["deterministic", "builtin", "claude-code", "codex", "opencode"],
        help="environment setup assistant (default: deterministic scanner)",
    )
    p.add_argument("--assistant-command", default="", help="override the assistant CLI command")
    p.add_argument("--assistant-model", default="", help="builtin model id / CLI model hint")
    p.add_argument("--assistant-base-url", default="", help="builtin OpenAI-compatible base URL")
    p.add_argument(
        "--assistant-version",
        default=os.environ.get("BENCHY_SETUP_ASSISTANT_VERSION", ""),
        help="fail closed unless the CLI reports this version (e.g. 2.3.0)",
    )
    p.add_argument(
        "--assistant-timeout",
        type=int,
        default=0,
        help="per-attempt assistant wall clock in seconds (default 120)",
    )
    p.add_argument(
        "--assistant-home",
        default=os.environ.get("BENCHY_SETUP_ASSISTANT_HOME", ""),
        help="pre-authenticated CLI config home (never the repo)",
    )
    p.add_argument("--freeze", action="store_true", help="freeze if all gates pass")
    p.set_defaults(func=cmd_harness_scan)

    p = h_sub.add_parser("list", help="list harness manifests")
    common(p)
    p.set_defaults(func=cmd_harness_list)

    p = h_sub.add_parser("show", help="show a harness")
    common(p)
    p.add_argument("harness_id")
    p.set_defaults(func=cmd_harness_show)

    p = h_sub.add_parser("freeze", help="freeze a gated manifest")
    common(p)
    p.add_argument("harness_id")
    p.add_argument("--reason", default="all required gates passed")
    p.set_defaults(func=cmd_harness_freeze)

    # benchmarks
    benchmarks = sub.add_parser("benchmarks", help="benchmark catalog")
    b_sub = benchmarks.add_subparsers(required=True)
    p = b_sub.add_parser("list", help="list benchmark versions")
    common(p)
    p.set_defaults(func=cmd_benchmarks_list)
    p = b_sub.add_parser("register", help="register a local or Terminal-Bench suite")
    common(p)
    p.add_argument("--name", required=True)
    p.add_argument("--source", required=True, help="suite directory or task directory")
    p.add_argument(
        "--license",
        default="",
        help="license override; Terminal-Bench derives it from task.toml metadata",
    )
    p.add_argument("--verifier-mode", default="patch", choices=["patch", "artifact"])
    p.add_argument("--version", default="1.0.0")
    p.add_argument("--terminal-bench", action="store_true")
    p.add_argument("--task-dir", action="append", default=[])
    p.add_argument(
        "--image-cache", default="", choices=["", "reuse", "rebuild"]
    )
    p.add_argument(
        "--image-visibility", default="", choices=["", "local", "private"]
    )
    p.add_argument("--image-namespace", default="")
    p.set_defaults(func=cmd_benchmarks_register)
    p = b_sub.add_parser("health", help="run task health gates for a benchmark version")
    common(p)
    p.add_argument("--benchmark-id", required=True)
    p.add_argument("--version", required=True)
    p.add_argument("--repeats", type=int, default=3)
    p.set_defaults(func=cmd_benchmarks_health)

    # suites (repository manifests: read-only, local context, no API)
    suites = sub.add_parser("suites", help="repository suite manifests")
    s_sub = suites.add_subparsers(required=True)
    p = s_sub.add_parser("list", help="list repository suites")
    common(p, needs_api=False)
    p.set_defaults(func=cmd_suites_list)
    p = s_sub.add_parser("show", help="show one suite manifest")
    common(p, needs_api=False)
    p.add_argument("name")
    p.set_defaults(func=cmd_suites_show)
    p = s_sub.add_parser("validate", help="validate one suite manifest (exit 1 on any violation)")
    common(p, needs_api=False)
    p.add_argument("name")
    p.set_defaults(func=cmd_suites_validate)

    # models
    models = sub.add_parser("models", help="model catalog and endpoints")
    m_sub = models.add_subparsers(required=True)
    p = m_sub.add_parser("list", help="list models")
    common(p)
    p.add_argument("--provider", default="")
    p.set_defaults(func=cmd_models_list)
    p = m_sub.add_parser("probe", help="probe an endpoint")
    common(p)
    p.add_argument("--endpoint-id", required=True)
    p.set_defaults(func=cmd_models_probe)
    p = m_sub.add_parser(
        "test-connection",
        help="validate a provider/model/base URL and test catalog + chat",
    )
    common(p)
    p.add_argument("--endpoint-id", default="")
    p.add_argument("--provider", default="")
    p.add_argument("--model-id", default="")
    p.add_argument("--base-url", default="")
    p.add_argument("--api-key-env", default="")
    p.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="read a pasted key from stdin instead of a command argument or shell history",
    )
    p.add_argument("--timeout", type=float, default=10.0)
    p.set_defaults(func=cmd_models_test_connection)
    p = m_sub.add_parser("rotate-key", help="rotate/replace an endpoint key")
    common(p)
    p.add_argument("--endpoint-id", required=True)
    p.add_argument("--api-key-env", default="")
    p.add_argument("--api-key-ref", default="")
    p.add_argument(
        "--api-key-stdin",
        action="store_true",
        help="read a pasted key from stdin; it is stored as a 0600 secret file",
    )
    p.add_argument("--reason", default="cli key rotation")
    p.add_argument("--idempotency-key", default="")
    p.set_defaults(func=cmd_models_rotate_key)
    p = m_sub.add_parser("delete-key", help="delete an endpoint key reference")
    common(p)
    p.add_argument("--endpoint-id", required=True)
    p.add_argument("--reason", default="cli key delete")
    p.add_argument("--idempotency-key", default="")
    p.set_defaults(func=cmd_models_delete_key)
    p = m_sub.add_parser(
        "preflight", help="entitlement, chat, and latency preflight for one model"
    )
    common(p)
    p.add_argument("model_ref", help="endpoint::model, endpoint/model, or raw model id")
    p.add_argument("--tasks", type=int, default=0, help="selected task count for the verdict")
    p.add_argument(
        "--full-run",
        dest="full_run",
        action="store_true",
        default=None,
        help="treat this as a full run even below the 12-task threshold",
    )
    p.set_defaults(func=cmd_models_preflight)
    p = m_sub.add_parser("endpoint", help="register an OpenAI-compatible endpoint")
    common(p)
    p.add_argument("--provider", default="openai-compatible")
    p.add_argument("--base-url", required=True)
    p.add_argument("--label", required=True)
    p.add_argument("--api-key-env", default="")
    p.add_argument("--api-key-ref", default="")
    p.add_argument("--model", default="")
    p.add_argument("--pricing", default="", help="JSON pricing, e.g. '{\"known\":true,\"input_per_1m\":1}'")
    p.set_defaults(func=cmd_models_endpoint)

    # agents / settings
    agents = sub.add_parser("agents", help="onboarding agent traces")
    a_sub = agents.add_subparsers(required=True)
    p = a_sub.add_parser("list", help="list agent runs")
    common(p)
    p.set_defaults(func=cmd_agents_list)

    p = sub.add_parser("settings", help="show runtime settings")
    common(p)
    p.set_defaults(func=cmd_settings)

    handoff = sub.add_parser("handoff", help="repository evaluation handoff (repo -> run -> checkpoints -> repair)")
    hf_sub = handoff.add_subparsers(required=True)
    p = hf_sub.add_parser("evaluate", help="clone, gate, freeze, plan, run, repair, and verify a repo")
    p.description = (
        "Clone, gate, freeze, plan, run, repair, and verify a repo. A repo that "
        "fails the onboarding gates prints a BLOCKED/UNSUPPORTED verdict (with the "
        "artifact path and sha256) and exits 4 (EXIT_BLOCKED)."
    )
    common(p, needs_api=False)
    p.add_argument("--repo", required=True, help="HTTPS repo URL, file path, or fixture://demo-harness")
    p.add_argument("--commit", default="")
    p.add_argument("--subdir", default=".")
    p.add_argument("--benchmark", default="")
    p.add_argument("--tasks", default="")
    p.add_argument("--model", default="", help="shorthand: one arm of models on --benchmark")
    p.add_argument(
        "--arm",
        action="append",
        default=[],
        help="repeatable BMV:model[,model...] arm (split on the first colon)",
    )
    p.add_argument("--family", default="terminal-bench", help="harness-family hint for the scan")
    p.add_argument("--trials", type=int, default=1)
    p.add_argument("--repeats", type=int, default=2)
    p.add_argument("--timeout", type=float, default=600.0)
    p.add_argument("--no-freeze", action="store_true")
    p.add_argument("--no-wait", action="store_true")
    p.set_defaults(func=cmd_handoff_evaluate)

    p = hf_sub.add_parser("checkpoints", help="list or preview-restore checkpoints for a run")
    common(p, needs_api=False)
    p.add_argument("run_id")
    p.add_argument("--trial-id", default="")
    p.set_defaults(func=cmd_handoff_checkpoints)

    p = hf_sub.add_parser("repair", help="execute bounded guardian repair actions for a run")
    common(p, needs_api=False)
    p.add_argument("run_id")
    p.add_argument("--manual", action="store_true", help="require human approval for auto actions")
    p.set_defaults(func=cmd_handoff_repair)

    # providers / nodes / autoscaling (handlers live in benchy.providers_cli)
    from benchy.providers_cli import register_providers_subcommands

    providers = sub.add_parser("providers", help="execution providers and conformance")
    pr_sub = providers.add_subparsers(required=True)
    register_providers_subcommands(pr_sub)

    nodes = sub.add_parser("nodes", help="execution nodes (drain/preempt)")
    nd_sub = nodes.add_subparsers(required=True)
    nd_sub._register_providers = None  # placeholder for symmetry
    # Reuse Track-V handlers under the nodes namespace.
    p = nd_sub.add_parser("list", help="list registered nodes")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda args: _providers_nodes_list(args))
    p = nd_sub.add_parser("drain", help="drain a node")
    p.add_argument("node")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda args: _providers_nodes_drain(args))
    p = nd_sub.add_parser("preempt", help="checkpoint + preempt a node")
    p.add_argument("node")
    p.add_argument("--reason", default="preemption requested")
    p.add_argument(
        "--checkpoint-timeout",
        type=float,
        default=10.0,
        help="seconds to wait for the live worker to capture a checkpoint",
    )
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda args: _providers_nodes_preempt(args))

    autoscale = sub.add_parser("autoscale", help="autoscaling status and policy")
    as_sub = autoscale.add_subparsers(required=True)

    p = as_sub.add_parser("status", help="show autoscaling state")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda args: _providers_autoscale_status(args))
    p = as_sub.add_parser("tick", help="evaluate one autoscale tick")
    p.add_argument("--queued", type=int, default=0)
    p.add_argument("--idle-slots", type=int, default=0)
    p.add_argument("--spent-usd", type=float, default=0.0)
    p.add_argument("--queued-age-s", type=float, default=0.0)
    p.add_argument("--idle-since-s", type=float, default=0.0)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=lambda args: _providers_autoscale_tick(args))

    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return EXIT_OK
    func = getattr(args, "func", None)
    if func is None:
        # A parent command with no runnable action must not crash on args.func.
        parser.print_help(sys.stderr)
        return EXIT_USAGE
    try:
        return int(func(args))
    except ApiError as exc:
        print(f"API error ({exc.status}): {exc.payload.get('detail', exc.payload)}", file=sys.stderr)
        return EXIT_INFRA if exc.status == 0 else EXIT_USAGE
    except BenchyError as exc:
        print(f"{exc.code}: {exc.detail}", file=sys.stderr)
        return EXIT_USAGE
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - CLI must be honest
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INFRA


if __name__ == "__main__":
    raise SystemExit(main())
