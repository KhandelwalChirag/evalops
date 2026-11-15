"""Provider / nodes / autoscaling CLI helpers for Track V (Phase 3).

Consolidated here so ``benchy/cli.py`` stays owned by the orchestrator:
wire these handlers into the real CLI by adding the subcommands in the
docstring below. Until then every handler is importable and runnable via
``python -m benchy.providers_cli ...`` — that is the integration the
orchestrator reviews before editing ``cli.py``.

Commands the orchestrator should add to ``benchy/cli.py``::

    benchy providers check --provider modal
    benchy providers list
    benchy nodes list
    benchy nodes drain --node node_ssh_1
    benchy nodes preempt --node node_ssh_1 [--reason ...]
    benchy autoscale status
    benchy autoscale tick [--apply]

Wiring sketch (do not apply here; orchestrator owns cli.py)::

    from benchy.providers_cli import (
        cmd_providers_check, cmd_providers_list,
        cmd_nodes_list, cmd_nodes_drain, cmd_nodes_preempt,
        cmd_autoscale_status, cmd_autoscale_tick,
        register_providers_subcommands,
    )
    parser = build_parser()
    providers = parser.add_subparsers(dest="providers_command")
    register_providers_subcommands(providers)  # device below
"""

from __future__ import annotations

import argparse
import json
import sys
from contextlib import contextmanager
from typing import Any, Iterator, Optional

from benchy.autoscaling import AutoscaleConfig, AutoscaleObservation, Autoscaler, plan_sweep
from benchy.config import Settings
from benchy.nodes import LocalNodeManager, Node, NodeCapacity, PlacementRequest, local_node
from benchy.store import Store


def _print(value: Any, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(value, indent=2, sort_keys=True, default=str))
    elif isinstance(value, str):
        print(value)
    else:
        print(json.dumps(value, indent=2, sort_keys=True, default=str))


# ---------------------------------------------------------------------------
# providers
# ---------------------------------------------------------------------------


def build_provider(name: str):
    from evalops.provider_contract import get_provider

    return get_provider(name)


def cmd_providers_check(args: argparse.Namespace) -> int:
    from evalops.provider_contract import render_contract, run_contract

    for name in [n.strip() for n in (args.provider or "").split(",") if n.strip()] or ["fake"]:
        try:
            provider = build_provider(name)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        error = provider.startup_check()
        print(f"provider: {provider.name}")
        if error:
            print(f"  [skip] not ready: {error}")
            if getattr(args, "strict", False):
                return 3
            continue
        results = run_contract(provider)
        print(render_contract(results))
        if not all(r.ok for r in results):
            return 1
    return 0


def cmd_providers_list(args: argparse.Namespace) -> int:
    from evalops.provider_contract import PROVIDER_NAMES, provider_supported, provider_unsupported_reason

    rows = []
    for name in PROVIDER_NAMES:
        try:
            provider = build_provider(name)
            error = provider.startup_check()
        except Exception as exc:  # noqa: BLE001 - listing must not throw
            error = f"{type(exc).__name__}: {exc}"
        supported = provider_supported(name)
        reason = provider_unsupported_reason(name) or (error or "ready")
        rows.append({"provider": name, "supported": supported, "status": reason})
    if args.json:
        _print({"providers": rows}, True)
    else:
        for row in rows:
            mark = "supported" if row["supported"] else "not-supported"
            print(f"{row['provider']:<8} {mark:<13} {row['status']}")
    return 0


def _local_manager(settings: Settings | None = None,
                   *, store: Store | None = None) -> LocalNodeManager:
    """Build a manager on the durable registry (SQLite under ``BENCHY_HOME``).

    Node status and placements are persisted by :class:`LocalNodeManager`, so
    drain/preempt/autoscale survive across CLI invocations. Callers that create
    their own ``store`` own its lifetime; ``_manager`` below closes the one it
    opens.
    """
    settings = settings or Settings.load()
    store = store or Store(settings)
    return LocalNodeManager(store=store, auto_register_local=True)


@contextmanager
def _manager() -> Iterator[LocalNodeManager]:
    settings = Settings.load()
    store = Store(settings)
    try:
        yield LocalNodeManager(store=store, auto_register_local=True)
    finally:
        store.close()


def cmd_nodes_list(args: argparse.Namespace) -> int:
    with _manager() as manager:
        rows = [n.to_dict() for n in manager.nodes()]
    if args.json:
        _print({"nodes": rows}, True)
    else:
        for row in rows:
            print(f"{row['node_id']:<20} {row['kind']:<8} {row['status']:<10} "
                  f"{row['capacity']['cpus']:g} CPU / {row['capacity']['memory_mb']} MB "
                  f"x{row['capacity']['max_containers']}")
    return 0


def cmd_nodes_drain(args: argparse.Namespace) -> int:
    with _manager() as manager:
        if not any(node.node_id == args.node for node in manager.nodes()):
            print(f"error: node not found: {args.node}", file=sys.stderr)
            return 2
        manager.drain(args.node)
    print(f"drained {args.node}: no new placements; running trials finish")
    return 0


def cmd_nodes_preempt(args: argparse.Namespace) -> int:
    with _manager() as manager:
        # Proceed even if the registry row is missing: active leases on the
        # node are the durable truth and must still be requeued as NODE_LOST.
        report = manager.preempt(
            args.node,
            reason=args.reason or "preemption requested",
            checkpoint_timeout_s=float(
                getattr(args, "checkpoint_timeout", 10.0) or 10.0
            ),
        )
    if args.json:
        _print(report.to_dict(), True)
    else:
        print(f"preempted {args.node}: requeued={len(report.requeued)} "
              f"excluded={len(report.excluded)} "
              f"checkpointed={len(report.checkpointed)} "
              f"failures={len(report.checkpoint_failures)} "
              f"unavailable={len(report.checkpoint_unavailable)} "
              f"mode={report.checkpoint_mode}")
        for trial_id in report.checkpointed:
            print(f"  checkpointed {trial_id}")
        for detail in report.checkpoint_failures + report.checkpoint_unavailable:
            print(f"  no-checkpoint {detail}")
        for trial_id in report.requeued:
            print(f"  NODE_LOST requeued {trial_id}")
        for trial_id in report.excluded:
            print(f"  NODE_LOST excluded {trial_id} (retry budget exhausted)")
        if report.checkpoint_unavailable:
            print("  note: mid-trial resume is not implemented; a requeued trial "
                  "restarts from a clean environment even when a checkpoint exists")
    return 0


def cmd_autoscale_status(args: argparse.Namespace) -> int:
    with _manager() as manager:
        nodes = manager.nodes()
    active = len([n for n in nodes if n.status.value in {"ready", "starting"}])
    payload = {
        "active_nodes": active,
        "total_nodes": len(nodes),
        "config": AutoscaleConfig().to_dict(),
        "nodes": [n.to_dict() for n in nodes],
    }
    if args.json:
        _print(payload, True)
    else:
        print(f"nodes: {active}/{len(nodes)} active (min=1 max=4, cooldown=60s)")
    return 0


def cmd_autoscale_tick(args: argparse.Namespace) -> int:
    with _manager() as manager:
        autoscaler = Autoscaler(node_manager=manager)
        obs = AutoscaleObservation(
            queued=args.queued, idle_slots=args.idle_slots,
            active_nodes=len(manager.nodes()), idle_nodes=0, spent_usd=args.spent_usd,
            oldest_queued_age_s=args.queued_age_s, idle_since_s=args.idle_since_s,
        )
        decision = autoscaler.tick(obs, apply=bool(args.apply))
    if args.json:
        _print(decision.to_dict(), True)
    else:
        print(f"{decision.action}: {decision.reason}")
    return 0 if decision.budget_ok else 3


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--json", action="store_true", help="machine-readable JSON output")


def register_providers_subcommands(providers_sub: Any) -> None:
    """Orchestrator wiring helper: add Track V commands to a subparsers object."""
    p = providers_sub.add_parser("check", help="run the provider conformance contract")
    _add_common(p)
    p.add_argument("--provider", default="fake", help="provider name(s), comma-separated")
    p.add_argument("--strict", action="store_true", help="fail when a provider is not ready")
    p.set_defaults(func=cmd_providers_check)

    p = providers_sub.add_parser("list", help="list providers and support status")
    _add_common(p)
    p.set_defaults(func=cmd_providers_list)

    p = providers_sub.add_parser("nodes-list", help="list registered nodes")
    _add_common(p)
    p.set_defaults(func=cmd_nodes_list)

    p = providers_sub.add_parser("nodes-drain", help="drain a node (no new placements)")
    _add_common(p)
    p.add_argument("--node", required=True)
    p.set_defaults(func=cmd_nodes_drain)

    p = providers_sub.add_parser("nodes-preempt", help="checkpoint + preempt a node")
    _add_common(p)
    p.add_argument("--node", required=True)
    p.add_argument("--reason", default="preemption requested")
    p.add_argument("--checkpoint-timeout", type=float, default=10.0)
    p.set_defaults(func=cmd_nodes_preempt)

    p = providers_sub.add_parser("autoscale-status", help="show autoscaling state")
    _add_common(p)
    p.set_defaults(func=cmd_autoscale_status)

    p = providers_sub.add_parser("autoscale-tick", help="evaluate one autoscale tick")
    _add_common(p)
    p.add_argument("--queued", type=int, default=0)
    p.add_argument("--idle-slots", type=int, default=0)
    p.add_argument("--spent-usd", type=float, default=0.0)
    p.add_argument("--queued-age-s", type=float, default=0.0)
    p.add_argument("--idle-since-s", type=float, default=0.0)
    p.add_argument("--apply", action="store_true")
    p.set_defaults(func=cmd_autoscale_tick)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="benchy.providers", description=__doc__)
    sub = parser.add_subparsers(dest="command")
    register_providers_subcommands(sub)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
