"""``research.py ranges``, ``step``, ``steps`` and ``period``: the steps on a built strategy, by command (R104)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest import research_steps
from src.backtest.research_steps import StepRequest
from src.cli.research.strategy_backtest_commands import _day, _report
from src.core.currency import MissingRateError
from src.core.definitions import DefinitionStore
from src.core.errors import StrategyBacktestError
from src.core.research_store import ResearchPeriods, ResearchStore
from src.data.historical.providers import IBKR
from src.strategy.ranges import Range, numbers_of


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.backtest.strategy_runs import RunEvent
    from src.core.config import SystemConfig


__all__: list[str] = ["add_period_arguments", "add_ranges_arguments", "add_step_arguments", "add_steps_arguments"]

_IMPLEMENTATIONS = Path("src/strategy/implementations")


def add_ranges_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``ranges``."""
    parser.add_argument("name", metavar="NAME")
    parser.add_argument("--version", type=int, help="Default: the newest")
    _add_config(parser)


def add_step_arguments(parser: argparse.ArgumentParser) -> None:
    """The actions of ``step``."""
    actions = parser.add_subparsers(dest="action", required=True)
    for name, text in (
        ("search", "Try numbers over ranges on the days to develop"),
        ("walk-forward", "Choose on one period after the other and test on the next"),
        ("check", "Test the version on the unseen days and score it"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("name", metavar="NAME")
        action.add_argument("--version", type=int, help="Default: the newest")
        if name != "search":
            action.add_argument("--run", help="Backtest that tested the strategy, if it is written as code")
        if name != "check":
            action.add_argument("--start", required=name == "search", help="First day to develop (YYYYMMDD)")
            action.add_argument("--provider", default=IBKR, help="Whose prices to use (default: ibkr)")
        if name == "search":
            action.add_argument(
                "--ranges",
                required=True,
                metavar="FILE",
                help='JSON list of {"paths": [...], "values": [...]}, or - for the standard input',
            )
            action.add_argument("--estimate", action="store_true", help="Only say how many and how long, from one run")
        action.add_argument("--created-by", default="operator", help="Who asked for it (default: operator)")
        action.add_argument("--batch", help="Name of the batch of ideas that it belongs to")
        action.add_argument("--json", action="store_true", help="Write each event as one JSON object per line")
        _add_config(action)


def add_steps_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``steps``."""
    parser.add_argument("name", metavar="NAME")
    _add_config(parser)


def add_period_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``period``."""
    parser.add_argument("name", metavar="NAME")
    parser.add_argument("--unseen-from", required=True, metavar="YYYYMMDD", help="First day that is kept aside")
    _add_config(parser)


def _add_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=str, default=argparse.SUPPRESS, help="Path to config.yaml")


def _cmd_step(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run one step. Returns 0 if it finished, 1 if it failed and 3 if it was stopped."""
    if args.action == "search" and args.estimate:
        return _answer(lambda: _estimate(args, config))

    steps = {
        "search": research_steps.search,
        "walk-forward": research_steps.walk_forward,
        "check": research_steps.check,
    }

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        try:
            steps[args.action](
                _request(args),
                config,
                implementations=_IMPLEMENTATIONS,
                on_event=report,
                stop_requested=stop_requested,
            )
        except (StrategyBacktestError, MissingRateError) as exc:
            raise ValueError(str(exc)) from exc  # what `_report` answers with

    return _report(args, run)


def _estimate(args: argparse.Namespace, config: SystemConfig) -> dict[str, Any]:
    return {"ok": True, **research_steps.estimate(_request(args), config, implementations=_IMPLEMENTATIONS)}


def _request(args: argparse.Namespace) -> StepRequest:
    """What the options ask for. Raises ``ValueError`` or ``OSError``."""
    values: dict[str, Any] = {
        "strategy": args.name,
        "version": args.version,
        "created_by": args.created_by,
        "batch": args.batch,
    }
    if args.action != "search":
        values["run"] = args.run
    if args.action != "check":
        values["provider"] = args.provider
        values["start"] = None if args.start is None else _day(args.start)
    if args.action == "search":
        values["ranges"] = _ranges(args.ranges)
    return StepRequest(**values)


def _cmd_ranges(args: argparse.Namespace, config: SystemConfig) -> int:
    """List the numbers of a version that can be tried over ranges."""

    def answer() -> dict[str, Any]:
        stored = DefinitionStore(Path(config.storage.strategy_registry_db)).get(args.name, args.version)
        if stored is None:
            msg = f"there is no strategy {args.name}" + (f" version {args.version}" if args.version else "")
            raise ValueError(msg)
        numbers = [asdict(number) for number in numbers_of(dict(stored.definition))]
        return {"ok": True, "name": stored.name, "version": stored.version, "numbers": numbers}

    return _answer(answer)


def _cmd_steps(args: argparse.Namespace, config: SystemConfig) -> int:
    """All steps of a strategy, and what its newest version has and needs."""

    def answer() -> dict[str, Any]:
        database = Path(config.storage.strategy_registry_db)
        stored = DefinitionStore(database).get(args.name)
        if stored is None:
            msg = f"there is no strategy {args.name}"
            raise ValueError(msg)
        store = ResearchStore(database)
        covering = research_steps.covering_search(store, stored)
        return {
            "ok": True,
            "name": stored.name,
            "newest": {
                "version": stored.version,
                "needs_search": research_steps.needs_search(store, stored.name),
                "covering_search": None if covering is None else covering.step_id,
                "versions_tested": store.versions_tested(stored.name),
                "unseen_from": ResearchPeriods(database).unseen_from(stored.name),
            },
            "steps": [asdict(step) for step in store.steps(stored.name)],
        }

    return _answer(answer)


def _cmd_period(args: argparse.Namespace, config: SystemConfig) -> int:
    """Keep other days aside, as long as none of them has been shown."""

    def answer() -> dict[str, Any]:
        database = Path(config.storage.strategy_registry_db)
        if DefinitionStore(database).get(args.name) is None and not (_IMPLEMENTATIONS / f"{args.name}.py").exists():
            msg = f"there is no strategy {args.name}"
            raise ValueError(msg)
        day = _day(args.unseen_from)
        ResearchPeriods(database).change(args.name, day)
        return {"ok": True, "name": args.name, "unseen_from": day}

    return _answer(answer)


def _answer(make: Callable[[], dict[str, Any]]) -> int:
    """Write one JSON object. 1 if it was refused."""
    try:
        answer = make()
    except (ValueError, OSError, sqlite3.Error, StrategyBacktestError, MissingRateError) as exc:
        answer = {"ok": False, "problems": [{"field": "", "text": str(exc)}]}
    sys.stdout.write(json.dumps(answer, default=str) + "\n")
    return 0 if answer["ok"] else 1


def _ranges(file: str) -> list[Range]:
    """The ranges in *file*, or in the standard input for ``-``. Raises ``ValueError`` or ``OSError``."""
    text = sys.stdin.read() if file == "-" else Path(file).read_text(encoding="utf-8")
    values = json.loads(text)
    if not isinstance(values, list):
        msg = '--ranges must be a JSON list such as [{"paths": ["long.close_after"], "values": [2, 3, 5]}]'
        raise ValueError(msg)
    return [Range.model_validate(item) for item in values]
