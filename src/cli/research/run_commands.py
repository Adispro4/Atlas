"""``research.py runs`` and ``research.py reference``: saved backtests and reference runs, by command (R12, R104).

``runs`` and the changes of ``reference`` answer with one JSON object with
``ok``, and ``problems`` when it is refused. ``reference check`` writes JSON
lines as ``strategy-backtest --json`` does, and exits with 0 if every run is
the same, 1 if one differs or cannot be repeated, and 3 if it was stopped.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.references import check_references
from src.cli.research.strategy_backtest_commands import _stop_signals
from src.core.backtest_compare import RunData, compare_runs
from src.core.backtest_references import ReferenceStore
from src.core.backtest_results import BacktestStore, summary_figures


if TYPE_CHECKING:
    import argparse

    from src.core.backtest_results import Run
    from src.core.config import SystemConfig


__all__: list[str] = ["add_reference_arguments", "add_runs_arguments"]

_CURRENCIES = ("GBP", "USD")
_ALL_SIGNALS = 10**9
_STOPPED = 3


def add_runs_arguments(parser: argparse.ArgumentParser) -> None:
    """The actions of ``runs``."""
    actions = parser.add_subparsers(dest="action", required=True)
    listed = actions.add_parser("list", help="The saved backtests, newest first, without replays of releases")
    listed.add_argument("--strategy", help="Only runs with this strategy")
    listed.add_argument("--status", choices=["running", "finished", "failed", "stopped"], help="As stored")
    listed.add_argument("--created-by", help="Only runs that this one asked for")
    listed.add_argument("--batch", help="Only runs of this batch")
    show = actions.add_parser("show", help="One run with everything that the result page shows")
    show.add_argument("run", metavar="RUN")
    show.add_argument("--signals", action="store_true", help="With every signal and its orders")
    compare = actions.add_parser("compare", help="Two to four finished runs side by side")
    compare.add_argument("runs", metavar="RUN", nargs="+")
    compare.add_argument("--currency", choices=_CURRENCIES, default="GBP", help="Of the figures (default: GBP)")


def add_reference_arguments(parser: argparse.ArgumentParser) -> None:
    """The actions of ``reference``."""
    actions = parser.add_subparsers(dest="action", required=True)
    add = actions.add_parser("add", help="Mark a finished backtest as a reference")
    add.add_argument("run", metavar="RUN")
    add.add_argument("--note", help="Why it is kept")
    remove = actions.add_parser("remove", help="Take the mark back")
    remove.add_argument("run", metavar="RUN")
    actions.add_parser("list", help="The reference runs with the result of their last check")
    check = actions.add_parser("check", help="Repeat reference runs and list what differs")
    check.add_argument("runs", metavar="RUN", nargs="*", help="Without one, all of them")


def _cmd_runs(args: argparse.Namespace, config: SystemConfig) -> int:
    """Answers with one JSON object. 1 if it cannot."""
    actions = {"list": _list, "show": _show, "compare": _compare}
    try:
        answer = actions[args.action](args, Path(config.storage.strategy_registry_db))
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        answer = _refused("", str(exc))
    return _write(answer)


def _cmd_reference(args: argparse.Namespace, config: SystemConfig) -> int:
    """``add``, ``remove`` and ``list`` answer with one JSON object, ``check`` with JSON lines."""
    if args.action == "check":
        return _check(args, config)
    store = ReferenceStore(Path(config.storage.strategy_registry_db))
    answer: dict[str, Any]
    try:
        if args.action == "add":
            store.add(args.run, args.note)
            found = store.get(args.run)
            answer = {"ok": True, "reference": None if found is None else asdict(found)}
        elif args.action == "remove":
            if store.remove(args.run):
                answer = {"ok": True, "removed": args.run}
            else:
                answer = _refused("run", f"run {args.run} is not a reference")
        else:
            answer = {"ok": True, "references": [asdict(item) for item in store.all()]}
    except (ValueError, OSError, sqlite3.Error) as exc:
        answer = _refused("run", str(exc))
    return _write(answer)


def _check(args: argparse.Namespace, config: SystemConfig) -> int:
    def report(event: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(event, default=str) + "\n")
        sys.stdout.flush()

    try:
        with _stop_signals() as stop_requested:
            found = check_references(config, args.runs, on_event=report, stop_requested=stop_requested)
    except (ValueError, OSError, sqlite3.Error) as exc:
        report({"kind": "failed", "text": str(exc)})
        return 1
    if found.stopped:
        return _STOPPED
    return 0 if all(outcome == "same" for outcome in found.outcomes.values()) else 1


def _list(args: argparse.Namespace, database: Path) -> dict[str, Any]:
    marked = {item.run_id for item in ReferenceStore(database).all()}
    runs = [
        run
        for run in BacktestStore(database).runs()
        if (args.strategy is None or args.strategy in run.names)
        and (args.status is None or run.status == args.status)
        and (args.created_by is None or run.created_by == args.created_by)
        and (args.batch is None or run.batch == args.batch)
    ]
    return {
        "ok": True,
        "runs": [{**_head(run), "metrics": run.metrics, "reference": run.run_id in marked} for run in runs],
    }


def _show(args: argparse.Namespace, database: Path) -> dict[str, Any]:
    store = BacktestStore(database)
    run = store.run(args.run)
    if run is None:
        return _refused("run", f"there is no run {args.run}")
    trades = store.trades(run.run_id)
    figures = {}
    for currency in _CURRENCIES:
        if isinstance(view := run.metrics.get(currency), dict):
            equity = store.equity(run.run_id, currency).get("", [])
            figures[currency] = summary_figures(view, equity, trades, currency)
    reference = ReferenceStore(database).get(run.run_id)
    answer: dict[str, Any] = {
        "ok": True,
        "run": {
            **_head(run),
            "error": run.error,
            "notices": list(run.notices),
            "code_version": run.code_version,
            "release_id": run.release_id,
            "initial_equity_gbp": run.initial_equity,
            "request": dict(run.request),
            "settings": dict(run.settings),
        },
        "strategies": [
            {name: value for name, value in item.items() if name not in ("run_id", "form")}
            for item in store.strategies(run.run_id)
        ],
        "symbols": _without_run(store.symbols(run.run_id)),
        "figures": figures,
        **_comparison(store, run),
        "trades": _without_run(trades),
        "reference": None if reference is None else asdict(reference),
    }
    if args.signals:
        signals, _ = store.signals(run.run_id, "", 1, _ALL_SIGNALS)
        answer["signals"] = [{**row, "orders": _without_run(row["orders"])} for row in _without_run(signals)]
    return answer


def _comparison(store: BacktestStore, run: Run) -> dict[str, Any]:
    """``holding`` by currency, and ``cash``. Both are ``None`` for a run saved without them."""
    holding: dict[str, Any] = {}
    cash: dict[str, Any] = {}
    for currency in _CURRENCIES:
        found = store.holding_figures(run.run_id, currency)
        if "" in found:
            holding[currency] = {
                "portfolio": found[""]["holding"],
                "strategies": {name: item["holding"] for name, item in found.items() if name},
            }
            cash[currency] = found[""]["cash"]
    if not holding:
        return {"holding": None, "cash": None}
    return {"holding": holding, "cash": {"rate_pct": run.settings["backtest"]["cash_rate_pct"], **cash}}


def _compare(args: argparse.Namespace, database: Path) -> dict[str, Any]:
    if not 2 <= len(args.runs) <= 4 or len(set(args.runs)) != len(args.runs):  # noqa: PLR2004
        return _refused("run", "give two, three or four different runs")
    store = BacktestStore(database)
    found = []
    problems = []
    for run_id in args.runs:
        run = store.run(run_id)
        if run is None:
            problems.append({"field": "run", "text": f"there is no run {run_id}"})
        elif run.status != "finished":
            problems.append({"field": "run", "text": f"run {run_id} is not finished"})
        else:
            found.append(
                RunData(
                    run,
                    store.strategies(run_id),
                    store.symbols(run_id),
                    store.equity(run_id, args.currency).get("", []),
                    store.trades(run_id),
                )
            )
    if problems:
        return {"ok": False, "problems": problems}
    return {"ok": True, **compare_runs(found, args.currency)}


def _head(run: Run) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "title": run.title,
        "label": run.label,
        "status": run.status,
        "created_at": run.created_at,
        "finished_at": run.finished_at,
        "created_by": run.created_by,
        "batch": run.batch,
        "strategies": run.names,
        "first_day": run.first_day,
        "last_day": run.last_day,
    }


def _without_run(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{name: value for name, value in row.items() if name != "run_id"} for row in rows]


def _refused(field: str, text: str) -> dict[str, Any]:
    return {"ok": False, "problems": [{"field": field, "text": text}]}


def _write(answer: dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(answer, default=str) + "\n")
    return 0 if answer["ok"] else 1
