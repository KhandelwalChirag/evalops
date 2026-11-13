"""evalops CLI.

Commands:
    demo     full offline demonstration (fake provider; no Docker, no keys)
    health   run the deterministic health gates for one task
    run      execute a benchmark run (docker provider)
    verify   verify an evidence bundle by recomputing every hash
    report   print a run's report
"""

from __future__ import annotations

import argparse
import functools
import json
import re
import shutil
import sys
import time
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from evalops import __version__
from evalops.adapters.fake import FakeAdapter
from evalops.adapters.mini_swe_agent import MiniSweAgentAdapter
from evalops.adapters.oracle import OracleAdapter
from evalops.core.env import candidate_env_files, resolve_secret
from evalops.core.evidence import verify_bundle
from evalops.core.models import RunConfig
from evalops.core.recipe import Recipe
from evalops.core.resources import host_capacity
from evalops.core.secretstore import SecretStore
from evalops.exec.base import ExecutionProvider
from evalops.exec.fake import FakeProvider
from evalops.exec.local_docker import DockerProvider
from evalops.exec.ssh import SSHProvider
from evalops.health.gates import run_task_health
from evalops.markdown import headings, render_markdown  # noqa: F401  (docs page)
from evalops.models import PROVIDERS, agent_ready, fetch_catalog, probe_model, provider_preset
from evalops.orchestrator.artifact_verify import agent_recipe_for
from evalops.provider_contract import render_contract, run_contract
from evalops.init import cmd_init
from evalops.orchestrator.run import RunOrchestrator
from evalops.report.audit import (
    format_spend,
    render_automation_audit,
    trial_price_known,
    trial_unknown_price_calls,
)
from evalops.report.compare import compare_runs, render_markdown as render_comparison_markdown
from evalops.report.compare import to_dict as comparison_to_dict
from evalops.suite import TERMINAL_BENCH, SuiteError, load_suite, init_suite_interactively
from evalops.tasks.local import install_gold, load_gold_file, load_task_file
from evalops.tasks.terminal_bench import load_terminal_bench
from evalops.site import build_site
from evalops.tasks.demo import build_demo
from evalops.supervisor.llm import LlmSupervisor, LlmSupervisorConfig


def _provider(name: str) -> ExecutionProvider:
    if name == "fake":
        return FakeProvider()
    if name == "docker":
        return DockerProvider()
    if name == "ssh":
        return SSHProvider()
    raise ValueError(f"unknown provider: {name}")


def _check_provider(provider: ExecutionProvider) -> int | None:
    error = provider.startup_check()
    if error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    return None


def _llm_supervisor(args: argparse.Namespace) -> LlmSupervisor | None:
    if not getattr(args, "llm_diagnosis", False):
        return None
    if not args.llm_base_url or not args.llm_model:
        raise ValueError("--llm-diagnosis requires --llm-base-url and --llm-model")
    return LlmSupervisor(
        LlmSupervisorConfig(
            base_url=args.llm_base_url,
            model=args.llm_model,
            api_key=args.llm_api_key,
        )
    )


def health_gate(health: dict | None, *, force: bool) -> str | None:
    """Return a refusal message when a prior health report says BROKEN.

    A benchmark that failed its health gates (including sampled flakiness)
    should not be scored silently. `--force` is the explicit override.
    """
    if health is None or health.get("ok") or force:
        return None
    return (
        "task health is BROKEN (see the health report); refusing to run. "
        "Use --force to override, or fix/choose another task."
    )


def _load_health_report(secrets_dir: str, task_id: str) -> dict | None:
    path = Path(secrets_dir) / f"{task_id}.health.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


# --------------------------------------------------------------------------- demo


def cmd_demo(args: argparse.Namespace) -> int:
    setup = build_demo(args.root)
    provider = FakeProvider()

    print("== Task health (deterministic gates; zero agent tokens spent) ==\n")
    reports = {}
    for task_id, task in setup.tasks.items():
        report = run_task_health(provider, task, setup.recipes[task_id], setup.secrets, gold_runs=2)
        reports[task_id] = report
        print(report.render())
        print()

    runnable = [task_id for task_id in setup.tasks if reports[task_id].ok]
    broken = [task_id for task_id in setup.tasks if not reports[task_id].ok]
    print(f"runnable: {len(runnable)}/{len(setup.tasks)} tasks; broken: {broken}\n")

    print("== Run (fake provider, scripted agent) ==\n")
    adapter = FakeAdapter(scripts=setup.scripts, flaky=setup.flaky)
    config = RunConfig(
        run_id=args.run_id,
        tasks=runnable,
        harness="fake",
        harness_commit="demo",
        model="fake-model",
        trials_per_task=1,
        max_infra_retries=2,
        budget_usd=5.0,
        provider="fake",
    )

    # A demo must be re-runnable; real runs are immutable and refuse collision.
    stale = setup.root / "runs" / args.run_id
    if stale.exists():
        shutil.rmtree(stale)

    orchestrator = RunOrchestrator(
        provider=provider,
        adapter=adapter,
        secrets=setup.secrets,
        root_dir=setup.root / "runs",
        config=config,
        tasks=setup.tasks,
        recipes=setup.recipes,
    )
    result = orchestrator.execute(on_progress=_trial_progress, resume=getattr(args, "resume", False))

    print(f"run: {result.run_id}")
    print(
        f"  {result.summary['passed']} passed / {result.summary['scored']} scored · "
        f"excluded={result.summary['excluded']}"
    )
    print(f"  evidence bundle verification: {'OK' if result.bundle_ok else 'FAILED'}")
    print()
    print("== Trials ==")
    for r in result.results:
        line = f"  {r.task_id:<16} t{r.trial_index}  {r.state.value:<9}"
        if r.verdict:
            line += f" {r.verdict.value:<4}"
        if r.excluded:
            line += f" EXCLUDED ({r.exclude_reason})"
        if r.attempts > 1:
            line += f"  attempts={r.attempts}"
        print(line)
    print()
    print(render_automation_audit(result.audit))
    print()
    print(f"report:  {result.report_md}")
    print(f"html:    {result.report_html}")
    print(f"bundle:  {result.bundle_dir}")
    site_dir = build_site(setup.root / "runs", setup.root / "site")
    print(f"site:    {site_dir}/index.html        (landing)")
    print(f"dashboard: {site_dir}/dashboard.html")
    print(f"docs:    {site_dir}/docs.html")
    print(f"view:    uv run python -m evalops serve --runs {setup.root / 'runs'} --open")
    print(f"verify:  uv run python -m evalops verify {result.bundle_dir}")
    return 0


# ------------------------------------------------------------------------- health


def cmd_health(args: argparse.Namespace) -> int:
    provider = _provider(args.provider)
    failed = _check_provider(provider)
    if failed is not None:
        return failed

    task = load_task_file(args.task)
    secrets = SecretStore(args.secrets, tenant_id=args.tenant or None)
    if not secrets.has_gold(task.task_id):
        if not args.gold:
            print(
                f"error: no gold data for {task.task_id!r} in {args.secrets}; pass --gold GOLD.json",
                file=sys.stderr,
            )
            return 2
        install_gold(secrets, task.task_id, load_gold_file(args.gold))

    recipe = Recipe.from_task(
        task,
        adapter=args.provider,
        baseline_files=dict(task.files) if args.provider == "fake" else None,
    )
    report = run_task_health(provider, task, recipe, secrets, gold_runs=args.gold_runs)
    print(report.render())

    report_path = Path(args.secrets) / f"{task.task_id}.health.json"
    report_path.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nhealth report: {report_path}")
    return 0 if report.ok else 1


# ---------------------------------------------------------------------------- run


def _trial_progress(task_id: str, trial_index: int, result) -> None:
    """Print one line per trial so a long run feels responsive."""
    status = (
        "EXCLUDED"
        if result.excluded
        else (result.verdict.value if result.verdict else result.state.value)
    )
    trial = f"t{trial_index}" if result.trial_index is not None else f"t{trial_index}"
    print(
        f"  {task_id:40s} {trial:>4s}  {status:10s}  "
        f"{result.duration_s:5.1f}s  "
        f"{format_spend(result.cost_usd, trial_unknown_price_calls(result), price_known=trial_price_known(result))}"
    )


def cmd_run(args: argparse.Namespace) -> int:
    provider = _provider(args.provider)
    failed = _check_provider(provider)
    if failed is not None:
        return failed

    tasks = {}
    for task_path in args.task:
        task = load_task_file(task_path)
        tasks[task.task_id] = task

    secrets = SecretStore(args.secrets, tenant_id=args.tenant or None)
    for gold_path in args.gold:
        data = json.loads(Path(gold_path).read_text(encoding="utf-8"))
        task_id = data.get("task_id") or Path(gold_path).stem.replace(".gold", "")
        install_gold(secrets, task_id, {"gold_patch": data["gold_patch"], "gold_tests": data["gold_tests"]})

    adapter = FakeAdapter() if args.harness == "fake" else MiniSweAgentAdapter(max_steps=args.max_steps)
    recipes = {
        task_id: Recipe.from_task(
            task,
            adapter=adapter.name,
            baseline_files=dict(task.files) if args.harness == "fake" else None,
        )
        for task_id, task in tasks.items()
    }

    if not args.skip_health:
        print("== Task health ==\n")
        unhealthy = []
        for task_id, task in sorted(tasks.items()):
            if not secrets.has_gold(task_id):
                print(f"  {task_id}: skipped (no gold data installed)")
                continue
            report = run_task_health(provider, task, recipes[task_id], secrets, gold_runs=2)
            print(report.render())
            print()
            if not report.ok:
                unhealthy.append(task_id)
        if unhealthy and not args.force:
            print(f"refusing to run broken tasks: {unhealthy} (use --force to override)", file=sys.stderr)
            return 1

    run_id = args.run_id or f"run-{time.strftime('%Y%m%d-%H%M%S')}"
    config = RunConfig(
        run_id=run_id,
        tasks=list(tasks),
        harness=adapter.name,
        harness_commit=(
            args.harness_commit
            if args.harness_commit not in {"", "unknown"}
            else getattr(adapter, "package", "unknown")
        ),
        model=args.model,
        model_base_url=args.base_url,
        trials_per_task=args.trials,
        max_infra_retries=args.retries,
        budget_usd=args.budget,
        provider=args.provider,
        max_workers=args.workers,
        harness_config=_harness_config(adapter),
    )
    orchestrator = RunOrchestrator(
        provider=provider,
        adapter=adapter,
        secrets=secrets,
        root_dir=args.run_dir,
        config=config,
        tasks=tasks,
        recipes=recipes,
        gateway_upstream=args.base_url,
        gateway_api_key=args.api_key,
        gateway_advertise_host="host.docker.internal" if args.provider == "docker" else "",
        llm_supervisor=_llm_supervisor(args),
    )
    result = orchestrator.execute(on_progress=_trial_progress, resume=getattr(args, "resume", False))

    print(f"run complete: {result.run_id}")
    print(
        f"  {result.summary['passed']} passed / {result.summary['scored']} scored · "
        f"excluded={result.summary['excluded']} · "
        f"cost={format_spend(result.summary['cost_usd'], int(result.summary.get('unknown_price_calls') or 0), price_known=bool(result.summary.get('price_known', True)))}"
    )
    print(f"  bundle verification: {'OK' if result.bundle_ok else 'FAILED'}")
    print(f"  report: {result.report_md}")
    return 0 if result.bundle_ok else 1


# ---------------------------------------------------------------------------- tb


def _harness_config(adapter) -> dict:
    """Bounds that shaped the run, recorded in the manifest/report."""
    config: dict = {}
    if isinstance(adapter, MiniSweAgentAdapter):
        config["max_steps"] = adapter.max_steps
    return config


def _subset_exit_code(*, bundle_ok: bool, passed: int, expected: int) -> int:
    """Shell success means: the evidence verifies AND every selected task passed.

    A subset run with one task used to hardcode `passed == 1`; with two tasks
    that reported failure for a perfect run. Exclusions count as failure here —
    a run is not "green" if a task could not be measured.
    """
    return 0 if bundle_ok and expected > 0 and passed == expected else 1


def _load_tb_subset(args: argparse.Namespace) -> Optional[dict[str, tuple]]:
    """Load the Terminal-Bench tasks selected by repeated `--task-dir`.

    Deterministic order (sorted by task id) so a `--limit` subset is the same
    subset on every run. Returns None after printing an error.
    """
    loaded: list[tuple] = []
    seen_dirs: set[str] = set()
    for task_dir in args.task_dir:
        resolved = str(Path(task_dir).resolve())
        if resolved in seen_dirs:
            continue
        seen_dirs.add(resolved)
        task, gold = load_terminal_bench(task_dir)
        loaded.append((task, gold, task_dir))

    loaded.sort(key=lambda item: item[0].task_id)
    limit = getattr(args, "limit", 0) or 0
    if limit:
        loaded = loaded[:limit]

    subset: dict[str, tuple] = {}
    for task, gold, task_dir in loaded:
        if task.task_id in subset:
            print(f"error: duplicate task id {task.task_id!r} in the selected subset", file=sys.stderr)
            return None
        subset[task.task_id] = (task, gold, task_dir)
    if not subset:
        print("error: no tasks selected", file=sys.stderr)
        return None
    return subset


def cmd_tb_health(args: argparse.Namespace) -> int:
    subset = _load_tb_subset(args)
    if subset is None:
        return 2

    provider = _provider(args.provider)
    failed = _check_provider(provider)
    if failed is not None:
        return failed

    secrets = SecretStore(args.secrets, tenant_id=args.tenant or None)
    reports = []
    for task_id, (task, gold, task_dir) in subset.items():
        if not gold["gold_command"]:
            print(f"error: no solution/solve.sh in {task_dir}", file=sys.stderr)
            return 2
        secrets.put_gold_script(task.task_id, files=gold["gold_files"], command=gold["gold_command"])
        recipe = agent_recipe_for(task, adapter="oracle")

        print(f"terminal-bench task: {task.task_id} v{task.version} ({task.benchmark})")
        print(f"  verification: artifact · copy {task.verification['copy_paths']}")
        print(f"  agent image:  {task.verification['agent']['image_tag']}")
        print(f"  verifier img: {task.verification['verifier']['image_tag']}")
        print(f"  gold:         {task.metadata.get('task_dir')}/solution\n")

        report = run_task_health(provider, task, recipe, secrets, gold_runs=args.gold_runs)
        print(report.render())
        report_path = Path(args.secrets) / f"{task.task_id}.health.json"
        report_path.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        print(f"\nhealth report: {report_path}\n")
        reports.append((task.task_id, report))

    broken = [task_id for task_id, report in reports if not report.ok]
    print(f"subset health: {len(reports) - len(broken)}/{len(reports)} OK")
    if broken:
        print(f"  BROKEN: {', '.join(broken)}", file=sys.stderr)
    return 0 if not broken else 1


def cmd_tb_run(args: argparse.Namespace) -> int:
    subset = _load_tb_subset(args)
    if subset is None:
        return 2

    provider = _provider(args.provider)
    failed = _check_provider(provider)
    if failed is not None:
        return failed

    blocked: list[str] = []
    for task_id in subset:
        health = _load_health_report(args.secrets, task_id)
        if health is None:
            print(
                f"warning: no health report for {task_id}; "
                f"consider `evalops tb-health --task-dir ...` first",
                file=sys.stderr,
            )
            continue
        refusal = health_gate(health, force=args.force)
        if refusal:
            blocked.append(task_id)
    if blocked:
        print(f"error: task health is BROKEN for {', '.join(blocked)}; refusing to run. "
              f"Use --force to override, or fix/choose another task.", file=sys.stderr)
        return 1

    secrets = SecretStore(args.secrets, tenant_id=args.tenant or None)
    tasks = {}
    recipes = {}
    gold_by_task = {}
    for task_id, (task, gold, _task_dir) in subset.items():
        secrets.put_gold_script(task.task_id, files=gold["gold_files"], command=gold["gold_command"])
        gold_by_task[task.task_id] = (gold["gold_files"], gold["gold_command"])
        tasks[task.task_id] = task

    if args.harness == "oracle":
        adapter = OracleAdapter({}, "", gold_by_task=gold_by_task)
    elif args.harness == "mini-swe-agent":
        if not args.base_url:
            print("error: --harness mini-swe-agent requires --base-url (OpenAI-compatible endpoint)", file=sys.stderr)
            return 2
        adapter = MiniSweAgentAdapter(max_steps=args.max_steps)
    else:
        print(f"error: unknown harness {args.harness}", file=sys.stderr)
        return 2

    for task_id, task in tasks.items():
        recipes[task_id] = agent_recipe_for(task, adapter=adapter.name)

    if getattr(args, "timeout", 0):
        # A Terminal-Bench task may declare an 8-hour agent budget. For iteration
        # runs, cap it explicitly rather than waiting out a stuck harness.
        for recipe in recipes.values():
            recipe.timeout_seconds = int(args.timeout)

    if args.run_id:
        run_id = args.run_id
    elif len(tasks) == 1:
        run_id = f"tb-{next(iter(tasks))}-{time.strftime('%Y%m%d-%H%M%S')}"
    else:
        run_id = f"tb-subset{len(tasks)}-{time.strftime('%Y%m%d-%H%M%S')}"

    config = RunConfig(
        run_id=run_id,
        tasks=list(tasks),
        harness=adapter.name,
        harness_commit=(
            args.harness_commit
            if args.harness_commit not in {"", "unknown"}
            else getattr(adapter, "package", "unknown")
        ),
        model=args.model,
        model_base_url=args.base_url,
        trials_per_task=1,
        max_infra_retries=args.retries,
        budget_usd=args.budget,
        provider=args.provider,
        max_workers=args.workers,
        harness_config=_harness_config(adapter),
    )
    orchestrator = RunOrchestrator(
        provider=provider,
        adapter=adapter,
        secrets=secrets,
        root_dir=args.run_dir,
        config=config,
        tasks=tasks,
        recipes=recipes,
        gateway_upstream=args.base_url,
        gateway_api_key=args.api_key,
        gateway_advertise_host="host.docker.internal" if args.provider == "docker" else "",
        llm_supervisor=_llm_supervisor(args),
    )
    result = orchestrator.execute(on_progress=_trial_progress, resume=getattr(args, "resume", False))

    print(f"run complete: {result.run_id}")
    print(
        f"  {result.summary['passed']} passed / {result.summary['scored']} scored · "
        f"excluded={result.summary['excluded']} · "
        f"cost={format_spend(result.summary['cost_usd'], int(result.summary.get('unknown_price_calls') or 0), price_known=bool(result.summary.get('price_known', True)))}"
    )
    print(f"  bundle verification: {'OK' if result.bundle_ok else 'FAILED'}")
    print(f"  report: {result.report_md}")
    print(f"  html:   {result.report_html}")
    print(f"  bundle: {result.bundle_dir}")
    return _subset_exit_code(
        bundle_ok=result.bundle_ok,
        passed=result.summary["passed"],
        expected=len(tasks),
    )


# ------------------------------------------------------------------------- site


def cmd_site(args: argparse.Namespace) -> int:
    out = build_site(args.runs, args.out, title=args.title)
    print(f"landing:   {out / 'index.html'}")
    print(f"dashboard: {out / 'dashboard.html'}")
    print(f"docs:      {out / 'docs.html'}")
    print(f"open:      file://{Path(out).resolve() / 'index.html'}")
    print(f"serve:     uv run python -m evalops serve --runs {args.runs} --out {args.out}")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    out = build_site(args.runs, args.out, title=args.title)
    handler = functools.partial(SimpleHTTPRequestHandler, directory=str(out))
    server = ThreadingHTTPServer((args.host, args.port), handler)
    url = f"http://{args.host}:{args.port}/"
    print(f"serving {out} at {url}  (Ctrl+C to stop)")
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nstopped")
    finally:
        server.server_close()
    return 0


# ------------------------------------------------------------------------- verify


def cmd_verify(args: argparse.Namespace) -> int:
    ok, errors, manifest = verify_bundle(args.bundle)
    if ok:
        artifacts = len((manifest or {}).get("artifacts", []))
        digest = (manifest or {}).get("digest", "")[:16]
        print(f"OK: {args.bundle} verified ({artifacts} artifacts, digest {digest}…)")
        return 0
    print(f"FAILED: {args.bundle}", file=sys.stderr)
    for error in errors:
        print(f"  - {error}", file=sys.stderr)
    return 1


def cmd_report(args: argparse.Namespace) -> int:
    report_path = Path(args.run) / "report.md"
    if not report_path.exists():
        print(f"error: no report at {report_path}", file=sys.stderr)
        return 2
    print(report_path.read_text(encoding="utf-8"))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    try:
        comparison = compare_runs(args.a, args.b)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    text = (
        json.dumps(comparison_to_dict(comparison), indent=2, sort_keys=True)
        if args.json
        else render_comparison_markdown(comparison)
    )
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + ("\n" if not text.endswith("\n") else ""), encoding="utf-8")
        print(f"comparison written: {out}")
    else:
        print(text, end="")
    return 0


# --------------------------------------------------------------------------- suite


def _suite_key(suite, env_file: str = "", tenant: str = "") -> tuple[str, str]:
    """Resolve the user's key. Returns (value, source label); the value is
    never written to a manifest, a report, or a bundle."""
    env_files = candidate_env_files(env_file, suite_dir=suite.source.parent if suite.source else None)
    if tenant:
        env_files.insert(0, Path(f"{env_file}.tenant-{tenant}") if env_file else Path(f".env.tenant-{tenant}"))
    return resolve_secret(suite.api_key_env, env_files=env_files)


def _load_suite_tasks(suite, secrets: SecretStore) -> tuple[dict, dict, dict]:
    """Load tasks, install gold into the secret store, and build recipes."""
    tasks: dict[str, Task] = {}
    recipes: dict[str, Recipe] = {}
    golds: dict[str, dict] = {}

    for entry in suite.tasks:
        if entry.kind == TERMINAL_BENCH:
            task, gold = load_terminal_bench(entry.path)
            secrets.put_gold_script(task.task_id, files=gold["gold_files"], command=gold["gold_command"])
        else:
            task = load_task_file(entry.path)
            if not entry.gold:
                raise SuiteError(
                    f"local task {entry.path} needs a 'gold' file (the answer key never travels "
                    f"with the task)"
                )
            data = json.loads(Path(entry.gold).read_text(encoding="utf-8"))
            if "gold_patch" not in data or "gold_tests" not in data:
                raise SuiteError(f"gold file must contain 'gold_patch' and 'gold_tests': {entry.gold}")
            install_gold(secrets, task.task_id, data)
            gold = {"gold_files": {}, "gold_command": ""}
        if task.task_id in tasks:
            raise SuiteError(f"duplicate task id in suite: {task.task_id!r}")
        tasks[task.task_id] = task
        golds[task.task_id] = gold

    for task_id, task in tasks.items():
        if task.verification_mode == "artifact":
            recipes[task_id] = agent_recipe_for(task, adapter="oracle")
        else:
            recipes[task_id] = Recipe.from_task(task, adapter=suite.harness)
    return tasks, recipes, golds


def _suite_health(provider, suite, tasks, recipes, secrets, secrets_dir: str) -> list[tuple[str, bool]]:
    """Health-gate every task in the suite. Runs in parallel when workers > 1."""
    from concurrent.futures import ThreadPoolExecutor

    reports: dict[str, bool] = {}

    def check(task_id: str):
        recipe = recipes[task_id]
        report = run_task_health(provider, tasks[task_id], recipe, secrets, gold_runs=suite.gold_runs)
        path = Path(secrets_dir) / f"{task_id}.health.json"
        path.write_text(json.dumps(report.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return task_id, report.ok, report.render()

    order = sorted(tasks)
    workers = max(1, min(suite.max_workers, len(order)))
    if workers == 1:
        outcomes = [check(task_id) for task_id in order]
    else:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(check, order))

    for task_id, ok, rendered in outcomes:
        reports[task_id] = ok
        print(rendered)
        print()
    return [(task_id, reports[task_id]) for task_id in order]


def cmd_suite(args: argparse.Namespace) -> int:
    action = args.suite_command
    try:
        suite = load_suite(args.manifest)
    except SuiteError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if action == "validate":
        return _cmd_suite_validate(args, suite)
    return _cmd_suite_run(args, suite)


def _cmd_suite_validate(args: argparse.Namespace, suite) -> int:
    needs_key = suite.harness == "mini-swe-agent"
    key, source = _suite_key(suite, args.env_file) if needs_key else ("", "not required")
    print(f"suite: {suite.name}")
    if suite.description:
        print(f"  {suite.description}")
    print(f"  harness: {suite.harness} · model: {suite.model}")
    print(f"  endpoint: {suite.base_url or '(none)'}")
    print(f"  credential: {source}" + ("" if key or not needs_key else "  ← MISSING"))
    print(f"  workers: {suite.max_workers} · trials/task: {suite.trials_per_task} · budget: ${suite.budget_usd:.2f}")
    capacity = host_capacity()
    print(f"  local node: {capacity.describe()}")
    print(f"  tasks ({len(suite.tasks)}):")
    for entry in suite.tasks:
        print(f"    - {entry.describe()}")
    problems = []
    if suite.harness == "mini-swe-agent" and not key:
        problems.append(f"no API key found in {suite.api_key_env} (or a .env file)")
    print()
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 1
    print("suite is runnable")
    return 0


def _cmd_suite_run(args: argparse.Namespace, suite) -> int:
    provider = _provider(args.provider or suite.provider)
    failed = _check_provider(provider)
    if failed is not None:
        return failed

    key, key_source = _suite_key(suite, args.env_file, tenant=args.tenant)
    if suite.harness == "mini-swe-agent" and not key:
        print(
            f"error: no API key for {suite.api_key_env}. Set it in the environment or a .env file "
            f"next to the suite (never inside the manifest).",
            file=sys.stderr,
        )
        return 2

    secrets = SecretStore(args.secrets, tenant_id=args.tenant or None)
    try:
        tasks, recipes, golds = _load_suite_tasks(suite, secrets)
    except SuiteError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if not args.skip_health:
        print("== Task health ==\n")
        health = _suite_health(provider, suite, tasks, recipes, secrets, args.secrets)
        broken = [task_id for task_id, ok in health if not ok]
        if broken and not args.force:
            print(f"error: task health is BROKEN for {', '.join(broken)}; refusing to run.", file=sys.stderr)
            print("       Fix the task, or pass --force to run anyway (the failure stays visible).", file=sys.stderr)
            return 1
        print()

    # One run per model: the same tasks, the same verifier, a different model.
    # That is what makes `evalops compare` a real comparison.
    models = [m.strip() for m in (args.models or "").split(",") if m.strip()]
    if not models:
        models = list(getattr(suite, "models", []) or []) or [suite.model]

    outcomes = []
    for model in models:
        print(f"== run · {model} ==\n")
        result = _run_suite_once(
            args, suite, provider, secrets, tasks, recipes, golds, model, key, key_source,
            run_id_override=(
                f"{args.run_id}-{_slug(model)}" if args.run_id and len(models) > 1 else args.run_id
            ),
        )
        outcomes.append((model, result))
        print()

    print("== summary ==")
    for model, result in outcomes:
        print(
            f"  {model:48s} {result.summary['passed']}/{result.summary['scored']} scored · "
            f"excluded={result.summary['excluded']} · "
            f"bundle={'OK' if result.bundle_ok else 'FAILED'} · {result.run_id}"
        )
    if len(outcomes) > 1:
        print("\ncompare them with:")
        print("  evalops compare " + " ".join(f"runs/{r.run_id}" for _, r in outcomes))
    expected = len(tasks) * suite.trials_per_task
    return _subset_exit_code(
        bundle_ok=all(r.bundle_ok for _, r in outcomes),
        passed=sum(r.summary["passed"] for _, r in outcomes),
        expected=expected * len(outcomes),
    )


def _run_suite_once(
    args, suite, provider, secrets, tasks, recipes, golds, model, key, key_source,
    *, run_id_override: str = "",
):
    """One suite run against one model."""
    adapter = (
        FakeAdapter()
        if suite.harness == "fake"
        else (
            OracleAdapter(
                {},
                "",
                gold_by_task={
                    task_id: (gold["gold_files"], gold["gold_command"])
                    for task_id, gold in golds.items()
                },
            )
            if suite.harness == "oracle"
            else MiniSweAgentAdapter(max_steps=suite.max_steps)
        )
    )
    run_id = run_id_override or f"suite-{suite.name}-{_slug(model)}-{time.strftime('%Y%m%d-%H%M%S')}"
    harness_config = {"suite": suite.name, "api_key_source": key_source}
    if suite.harness == "mini-swe-agent":
        harness_config["max_steps"] = suite.max_steps
    if suite.timeout:
        harness_config["agent_timeout_s"] = int(suite.timeout)

    config = RunConfig(
        run_id=run_id,
        tasks=list(tasks),
        harness=adapter.name,
        harness_commit=(
            args.harness_commit
            if args.harness_commit not in {"", "unknown"}
            else getattr(adapter, "package", "unknown")
        ),
        model=model,
        model_base_url=suite.base_url,
        trials_per_task=suite.trials_per_task,
        max_infra_retries=suite.retries,
        budget_usd=suite.budget_usd,
        provider=provider.name,
        max_workers=suite.max_workers,
        harness_config=harness_config,
    )

    run_recipes = {
        task_id: (
            agent_recipe_for(task, adapter=adapter.name)
            if task.verification_mode == "artifact"
            else Recipe.from_task(task, adapter=adapter.name)
        )
        for task_id, task in tasks.items()
    }
    if suite.timeout:
        # A task may declare an 8-hour agent budget. For an iteration suite,
        # cap it explicitly and disclose the cap in the run config.
        for recipe in run_recipes.values():
            recipe.timeout_seconds = int(suite.timeout)
    orchestrator = RunOrchestrator(
        provider=provider,
        adapter=adapter,
        secrets=secrets,
        root_dir=args.run_dir,
        config=config,
        tasks=tasks,
        recipes=run_recipes,
        gateway_upstream=suite.base_url if suite.harness == "mini-swe-agent" else "",
        gateway_api_key=key if suite.harness == "mini-swe-agent" else "",
        gateway_advertise_host="host.docker.internal" if provider.name == "docker" else "",
        llm_supervisor=_llm_supervisor(args),
    )
    result = orchestrator.execute(on_progress=_trial_progress, resume=getattr(args, "resume", False))

    print(f"run complete: {result.run_id}")
    print(
        f"  {result.summary['passed']} passed / {result.summary['scored']} scored · "
        f"excluded={result.summary['excluded']} · "
        f"cost={format_spend(result.summary['cost_usd'], int(result.summary.get('unknown_price_calls') or 0), price_known=bool(result.summary.get('price_known', True)))}"
    )
    print(f"  bundle verification: {'OK' if result.bundle_ok else 'FAILED'}")
    print(f"  report: {result.report_md}")
    print(f"  html:   {result.report_html}")
    print(f"  bundle: {result.bundle_dir}")
    return result


def _slug(text: str) -> str:
    """A filesystem-friendly tag for a model id."""
    cleaned = re.sub(r"[^a-zA-Z0-9._-]+", "-", text or "model").strip("-")
    return cleaned[-48:] or "model"


def cmd_provider(args: argparse.Namespace) -> int:
    """Conformance check for an execution provider.

    A new provider (Modal, E2B, a remote node) must pass this before it is
    allowed near a scored run.
    """
    provider = _provider(args.provider)
    results = run_contract(provider)
    print(f"provider: {provider.name}")
    print(render_contract(results))
    return 0 if all(r.ok for r in results) else 1


def cmd_models(args: argparse.Namespace) -> int:
    """List (and optionally probe) the models a provider actually serves."""
    try:
        preset = provider_preset(args.provider)
    except KeyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    key, source = resolve_secret(
        preset["api_key_env"],
        env_files=candidate_env_files(args.env_file),
    )
    base_url = args.base_url or preset["base_url"]
    catalog = fetch_catalog(base_url, key)
    if not catalog:
        print(
            f"error: could not read the model catalog from {base_url} "
            f"(credential: {source})",
            file=sys.stderr,
        )
        return 2

    shown = catalog if args.all else agent_ready(catalog)
    if args.probe:
        shown = [probe_model(base_url, key, m.model_id) for m in shown]

    if args.json:
        print(
            json.dumps(
                [
                    {
                        "model_id": m.model_id,
                        "tags": m.tags,
                        "context_length": m.context_length,
                        "live": m.live,
                        "detail": m.detail,
                    }
                    for m in shown
                ],
                indent=2,
            )
        )
        return 0

    print(f"{preset['label']} · {base_url} · credential {source}")
    print(f"{len(shown)} model(s){'' if args.all else ' agent-ready'}\n")
    for model in shown:
        flags = ",".join(t for t in model.tags if t != "chat")
        mark = "" if model.live is None else ("  ✓" if model.live else "  ✗")
        detail = f"  {model.detail}" if model.detail else ""
        print(f"  {model.model_id:52s} {flags:22s}{mark}{detail}")
    return 0


def cmd_key(args: argparse.Namespace) -> int:
    """Manage the user's own credentials in a `.env` file.

    The value is never echoed, never stored anywhere else, and never ends up
    in a manifest, a report, or a bundle. With `--tenant`, a separate
    `.env.tenant-<name>` file is used so tenants never share credentials.
    """
    import getpass

    from evalops.core.env import list_secrets, mask, remove_secret, set_secret

    path = Path(args.file)
    if args.tenant:
        path = Path(f"{path}.tenant-{args.tenant}")
    if args.key_command == "set":
        name = args.name
        if not name or "=" in name:
            print("error: a variable name is required (e.g. NVIDIA_NIM_API_KEY)", file=sys.stderr)
            return 2
        value = getpass.getpass(f"{name} (input hidden): ").strip()
        if not value:
            print("error: empty value; nothing written", file=sys.stderr)
            return 2
        set_secret(name, value, path)
        print(f"stored {name} in {path}  ({mask(value)})")
        return 0

    if args.key_command == "remove":
        if remove_secret(args.name, path):
            print(f"removed {args.name} from {path}")
            return 0
        print(f"error: {args.name} is not in {path}", file=sys.stderr)
        return 2

    values = list_secrets(path)
    if not values:
        print(f"no variables in {path}")
        return 0
    for name, value in sorted(values.items()):
        print(f"  {name:28s} {mask(value)}")
    return 0


def cmd_init(args) -> int:
    """Guided setup: environment, keys, provider check, example suite, health gate."""
    from evalops.init import cmd_init as _cmd_init

    return _cmd_init(args)


def cmd_suite_init(args) -> int:
    """Interactive suite manifest generator: pick tasks and models."""
    from evalops.suite import init_suite_interactively

    task_dir = Path(args.task_dir)
    env_file = Path(args.env_file or ".env")
    try:
        init_suite_interactively(task_dir, env_file)
    except SuiteError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


# --------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="evalops", description="Trustworthy benchmark ops for coding agents")
    parser.add_argument("--version", action="version", version=f"evalops {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="full offline demonstration (fake provider)")
    p_demo.add_argument("--root", default="runs-demo")
    p_demo.add_argument("--run-id", default="demo")
    p_demo.set_defaults(func=cmd_demo)

    p_init = sub.add_parser("init", help="guided setup: environment, keys, provider, first run")
    p_init.add_argument("--env-file", default=".env", help="credentials file to read/write")
    p_init.set_defaults(func=cmd_init)

    p_health = sub.add_parser("health", help="run task health gates")
    p_health.add_argument("--task", required=True, help="task JSON file")
    p_health.add_argument("--gold", help="gold JSON file (installed into the secret store if missing)")
    p_health.add_argument("--provider", default="fake", choices=["fake", "docker", "ssh"])
    p_health.add_argument("--secrets", default=".evalops/secrets")
    p_health.add_argument("--gold-runs", type=int, default=2)
    p_health.set_defaults(func=cmd_health)

    p_run = sub.add_parser("run", help="execute a benchmark run")
    p_run.add_argument("--task", action="append", required=True, help="task JSON file (repeatable)")
    p_run.add_argument("--gold", action="append", default=[], help="gold JSON file (repeatable)")
    p_run.add_argument("--provider", default="docker", choices=["fake", "docker", "ssh"])
    p_run.add_argument("--harness", default="mini-swe-agent", choices=["fake", "mini-swe-agent"])
    p_run.add_argument("--harness-commit", default="unknown")
    p_run.add_argument("--model", default="unknown")
    p_run.add_argument("--base-url", default="", help="upstream OpenAI-compatible URL the gateway proxies to")
    p_run.add_argument("--api-key", default="")
    p_run.add_argument("--trials", type=int, default=1)
    p_run.add_argument("--workers", type=int, default=1,
                       help="run independent tasks in parallel (local multi-node)")
    p_run.add_argument("--retries", type=int, default=2)
    p_run.add_argument("--max-steps", type=int, default=60,
                       help="harness step bound (mini-swe-agent; 0 = unbounded)")
    p_run.add_argument("--budget", type=float, default=5.0)
    p_run.add_argument("--run-dir", default="runs")
    p_run.add_argument("--run-id", default="")
    p_run.add_argument("--secrets", default=".evalops/secrets")
    p_run.add_argument("--tenant", default="", help="tenant isolation scope")
    p_run.add_argument("--skip-health", action="store_true")
    p_run.add_argument("--force", action="store_true", help="run even if health gates fail")
    p_run.add_argument("--resume", action="store_true",
                       help="continue an unfinished run from its SQLite checkpoints")
    p_run.add_argument("--llm-diagnosis", action="store_true", help="enable proposal-only LLM supervisor")
    p_run.add_argument("--llm-base-url", default="")
    p_run.add_argument("--llm-model", default="")
    p_run.add_argument("--llm-api-key", default="")
    p_run.set_defaults(func=cmd_run)

    p_verify = sub.add_parser("verify", help="verify an evidence bundle")
    p_verify.add_argument("bundle")
    p_verify.set_defaults(func=cmd_verify)

    p_site = sub.add_parser("site", help="build the static run dashboard")
    p_site.add_argument("--runs", default="runs")
    p_site.add_argument("--out", default="site")
    p_site.add_argument("--title", default="evalops")
    p_site.set_defaults(func=cmd_site)

    p_serve = sub.add_parser("serve", help="build and serve the dashboard locally")
    p_serve.add_argument("--runs", default="runs")
    p_serve.add_argument("--out", default=".evalops/site")
    p_serve.add_argument("--title", default="evalops")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--open", action="store_true", help="open the dashboard in a browser")
    p_serve.set_defaults(func=cmd_serve)

    p_report = sub.add_parser("report", help="print a run report")
    p_report.add_argument("--run", required=True, help="run directory")
    p_report.set_defaults(func=cmd_report)

    p_compare = sub.add_parser("compare", help="paired comparison of two runs")
    p_compare.add_argument("a", help="baseline run directory")
    p_compare.add_argument("b", help="candidate run directory")
    p_compare.add_argument("--json", action="store_true", help="machine-readable output")
    p_compare.add_argument("--out", default="", help="write the comparison to this path")
    p_compare.set_defaults(func=cmd_compare)

    p_suite = sub.add_parser("suite", help="run a suite manifest (many tasks, one command)")
    p_suite_sub = p_suite.add_subparsers(dest="suite_command", required=True)

    p_suite_validate = p_suite_sub.add_parser("validate", help="check a suite manifest without running it")
    p_suite_validate.add_argument("manifest", help="path to suite.json")
    p_suite_validate.add_argument("--env-file", default="", help="explicit .env file to read credentials from")
    p_suite_validate.add_argument("--tenant", default="", help="tenant isolation scope")
    p_suite_validate.set_defaults(func=cmd_suite)

    p_suite_init = p_suite_sub.add_parser("init", help="generate a suite manifest interactively")
    p_suite_init.add_argument("task_dir", help="directory of Terminal-Bench task folders")
    p_suite_init.add_argument("--env-file", default=".env", help="credentials file to read models from")
    p_suite_init.set_defaults(func=cmd_suite_init)

    p_suite_run = p_suite_sub.add_parser("run", help="run a suite")
    p_suite_run.add_argument("manifest", help="path to suite.json")
    p_suite_run.add_argument("--provider", default="", choices=["", "fake", "docker", "ssh"])
    p_suite_run.add_argument("--env-file", default="", help="explicit .env file to read credentials from")
    p_suite_run.add_argument("--tenant", default="", help="tenant isolation scope")
    p_suite_run.add_argument("--run-dir", default="runs")
    p_suite_run.add_argument("--run-id", default="")
    p_suite_run.add_argument("--secrets", default=".evalops/secrets")
    p_suite_run.add_argument("--skip-health", action="store_true")
    p_suite_run.add_argument("--models", default="",
                             help="comma-separated model ids; one run per model")
    p_suite_run.add_argument("--force", action="store_true", help="run even if a task's health is BROKEN")
    p_suite_run.add_argument("--resume", action="store_true",
                             help="continue unfinished suite runs from SQLite checkpoints")
    p_suite_run.add_argument("--harness-commit", default="unknown")
    p_suite_run.set_defaults(func=cmd_suite)

    p_provider = sub.add_parser("provider", help="execution provider tools")
    p_provider_sub = p_provider.add_subparsers(dest="provider_command", required=True)
    p_provider_check = p_provider_sub.add_parser(
        "check", help="run the provider conformance contract"
    )
    p_provider_check.add_argument("--provider", default="docker", choices=["fake", "docker", "ssh"])
    p_provider_check.set_defaults(func=cmd_provider)
    p_models = sub.add_parser("models", help="what a provider actually serves")
    p_models_sub = p_models.add_subparsers(dest="models_command", required=True)
    p_models_list = p_models_sub.add_parser("list", help="list models (agent-ready by default)")
    p_models_list.add_argument("--provider", default="nvidia-nim", choices=sorted(PROVIDERS))
    p_models_list.add_argument("--base-url", default="", help="override the provider endpoint")
    p_models_list.add_argument("--env-file", default="")
    p_models_list.add_argument("--all", action="store_true", help="include non-chat models")
    p_models_list.add_argument("--probe", action="store_true", help="send one request per model")
    p_models_list.add_argument("--json", action="store_true")
    p_models_list.set_defaults(func=cmd_models)

    p_key = sub.add_parser("key", help="manage your own credentials in a .env file")
    p_key_sub = p_key.add_subparsers(dest="key_command", required=True)
    p_key_set = p_key_sub.add_parser("set", help="store a value (input hidden)")
    p_key_set.add_argument("name", help="variable name, e.g. NVIDIA_NIM_API_KEY")
    p_key_set.add_argument("--file", default=".env")
    p_key_set.add_argument("--tenant", default="", help="tenant isolation scope")
    p_key_set.set_defaults(func=cmd_key)
    p_key_list = p_key_sub.add_parser("list", help="show stored variables (masked)")
    p_key_list.add_argument("--file", default=".env")
    p_key_list.add_argument("--tenant", default="", help="tenant isolation scope")
    p_key_list.set_defaults(func=cmd_key)
    p_key_remove = p_key_sub.add_parser("remove", help="delete a variable")
    p_key_remove.add_argument("name")
    p_key_remove.add_argument("--file", default=".env")
    p_key_remove.add_argument("--tenant", default="", help="tenant isolation scope")
    p_key_remove.set_defaults(func=cmd_key)

    p_tbh = sub.add_parser("tb-health", help="health gates for Terminal-Bench task directories")
    p_tbh.add_argument("--task-dir", required=True, action="append",
                       help="task directory; repeat to sample a subset")
    p_tbh.add_argument("--limit", type=int, default=0, help="keep only the first N tasks (sorted by id)")
    p_tbh.add_argument("--provider", default="docker", choices=["fake", "docker", "ssh"])
    p_tbh.add_argument("--gold-runs", type=int, default=2)
    p_tbh.add_argument("--secrets", default=".evalops/secrets")
    p_tbh.add_argument("--tenant", default="", help="tenant isolation scope")
    p_tbh.set_defaults(func=cmd_tb_health)

    p_tbr = sub.add_parser("tb-run", help="run a Terminal-Bench task subset")
    p_tbr.add_argument("--task-dir", required=True, action="append",
                       help="task directory; repeat to run a subset")
    p_tbr.add_argument("--limit", type=int, default=0, help="keep only the first N tasks (sorted by id)")
    p_tbr.add_argument("--provider", default="docker", choices=["fake", "docker", "ssh"])
    p_tbr.add_argument("--harness", default="oracle", choices=["oracle", "mini-swe-agent"])
    p_tbr.add_argument("--harness-commit", default="unknown")
    p_tbr.add_argument("--model", default="unknown")
    p_tbr.add_argument("--base-url", default="")
    p_tbr.add_argument("--api-key", default="")
    p_tbr.add_argument("--tenant", default="", help="tenant isolation scope")
    p_tbr.add_argument("--retries", type=int, default=1)
    p_tbr.add_argument("--workers", type=int, default=1,
                       help="run independent tasks in parallel (local multi-node)")
    p_tbr.add_argument("--max-steps", type=int, default=60,
                       help="harness step bound (mini-swe-agent; 0 = unbounded)")
    p_tbr.add_argument("--timeout", type=int, default=0,
                       help="cap agent wall-clock seconds (default: the task's declared budget)")
    p_tbr.add_argument("--budget", type=float, default=5.0)
    p_tbr.add_argument("--run-dir", default="runs")
    p_tbr.add_argument("--run-id", default="")
    p_tbr.add_argument("--secrets", default=".evalops/secrets")
    p_tbr.add_argument("--force", action="store_true", help="run even if the health report is BROKEN")
    p_tbr.add_argument("--resume", action="store_true",
                       help="continue an unfinished run from its SQLite checkpoints")
    p_tbr.add_argument("--llm-diagnosis", action="store_true", help="enable proposal-only LLM supervisor")
    p_tbr.add_argument("--llm-base-url", default="")
    p_tbr.add_argument("--llm-model", default="")
    p_tbr.add_argument("--llm-api-key", default="")
    p_tbr.set_defaults(func=cmd_tb_run)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # surface a clean message; tracebacks stay in tests
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
