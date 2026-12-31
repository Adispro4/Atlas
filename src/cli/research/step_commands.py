"""``research.py ranges``, ``step``, ``steps``, ``cycle``, ``period`` and ``path``: the steps on a strategy, by command.

The commands are those of R104. ``path`` says where each strategy stands (R69).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest import cycle, research_path, research_steps, robustness
from src.backtest.research_steps import StepRequest
from src.cli.research.strategy_backtest_commands import _day, _report
from src.core.criteria import CriteriaLog, criteria_of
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


__all__: list[str] = [
    "add_cycle_arguments",
    "add_path_arguments",
    "add_period_arguments",
    "add_ranges_arguments",
    "add_step_arguments",
    "add_steps_arguments",
]

_IMPLEMENTATIONS = Path("src/strategy/implementations")
_STEPS = {
    "search": research_steps.search,
    "walk-forward": research_steps.walk_forward,
    "check": research_steps.check,
    "costs": robustness.costs,
    "stress": robustness.stress,
    "monte-carlo": robustness.monte_carlo,
    "correlation": robustness.correlation,
}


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
        ("costs", "Run a tested period again with doubled costs"),
        ("stress", "Run the periods of stress_test.scenarios"),
        ("monte-carlo", "Draw likely years from the daily returns"),
        ("correlation", "Compare the unseen days with those of the other strategies"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("name", metavar="NAME")
        action.add_argument("--version", type=int, help="Default: the newest")
        if name in ("walk-forward", "check"):
            action.add_argument("--run", help="Backtest that tested the strategy, if it is written as code")
        elif name != "search":
            action.add_argument("--run", help="Backtest to begin at (default: of the newest check, else the newest)")
        if name in ("search", "walk-forward"):
            action.add_argument("--start", required=name == "search", help="First day to develop (YYYYMMDD)")
            action.add_argument("--provider", default=IBKR, help="Whose prices to use (default: ibkr)")
        if name == "search":
            _add_ranges_file(action, required=True)
            action.add_argument("--estimate", action="store_true", help="Only say how many and how long, from one run")
        _add_report_options(action)
    show = actions.add_parser("show", help="Everything saved of one step, as JSON")
    show.add_argument("step_id", metavar="ID")
    _add_config(show)


def add_cycle_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``cycle``."""
    parser.add_argument("name", metavar="NAME")
    parser.add_argument("--version", type=int, help="Default: the newest")
    parser.add_argument("--run", help="Backtest that tested the strategy, if it is written as code")
    parser.add_argument("--start", help="First day to develop (YYYYMMDD)")
    _add_ranges_file(parser, required=False)
    parser.add_argument(
        "--until", choices=[name.replace("_", "-") for name in cycle.STEPS], help="Stop after this step"
    )
    parser.add_argument("--one-step", action="store_true", help="Stop after the first step that had to run")
    _add_report_options(parser)


def _add_ranges_file(parser: argparse.ArgumentParser, *, required: bool) -> None:
    parser.add_argument(
        "--ranges",
        required=required,
        metavar="FILE",
        help='JSON list of {"paths": [...], "values": [...]}, or - for the standard input',
    )


def _add_report_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--created-by", default="operator", help="Who asked for it (default: operator)")
    parser.add_argument("--batch", help="Name of the batch of ideas that it belongs to")
    parser.add_argument("--json", action="store_true", help="Write each event as one JSON object per line")
    _add_config(parser)


def add_steps_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``steps``."""
    parser.add_argument("name", metavar="NAME")
    _add_config(parser)


def add_period_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``period``."""
    parser.add_argument("name", metavar="NAME")
    parser.add_argument("--unseen-from", required=True, metavar="YYYYMMDD", help="First day that is kept aside")
    _add_config(parser)


def add_path_arguments(parser: argparse.ArgumentParser) -> None:
    """The arguments of ``path``."""
    parser.add_argument("names", nargs="*", metavar="NAME", help="Default: every strategy that is not deleted")
    parser.add_argument("--version", type=int, help="With exactly one name. Default: the newest")
    _add_config(parser)


def _record_criteria(config: SystemConfig) -> None:
    """Keep the marks of today if they changed (R69). Raises ``sqlite3.Error`` or ``OSError``."""
    CriteriaLog(Path(config.storage.strategy_registry_db)).record(config)


def _add_config(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--config", type=str, default=argparse.SUPPRESS, help="Path to config.yaml")


def _cmd_step(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run one step. Returns 0 if it finished, 1 if it failed and 3 if it was stopped."""
    if args.action == "show":
        return _answer(lambda: _show(args, config))
    if args.action == "search" and args.estimate:
        return _answer(lambda: _estimate(args, config))

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        try:
            if args.action == "check":
                _record_criteria(config)
            _STEPS[args.action](
                _request(args),
                config,
                implementations=_IMPLEMENTATIONS,
                on_event=report,
                stop_requested=stop_requested,
            )
        except (StrategyBacktestError, MissingRateError) as exc:
            raise ValueError(str(exc)) from exc  # what `_report` answers with

    return _report(args, run)


def _cmd_cycle(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run the full cycle. Returns 0 if it finished, 1 if it failed and 3 if it was stopped."""

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        try:
            _record_criteria(config)
            cycle.cycle(
                _request(args),
                config,
                implementations=_IMPLEMENTATIONS,
                on_event=report,
                stop_requested=stop_requested,
                until=None if args.until is None else args.until.replace("-", "_"),
                one_step=args.one_step,
            )
        except (StrategyBacktestError, MissingRateError) as exc:
            raise ValueError(str(exc)) from exc

    return _report(args, run)


def _show(args: argparse.Namespace, config: SystemConfig) -> dict[str, Any]:
    store = ResearchStore(Path(config.storage.strategy_registry_db))
    step = store.get(args.step_id)
    if step is None:
        msg = f"there is no step {args.step_id}"
        raise ValueError(msg)
    return {
        "ok": True,
        "step": asdict(step),
        "tries": [asdict(one) for one in store.tries(step.step_id)],
        "days": [asdict(one) for one in store.days(step.step_id)],
    }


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
    for name in ("run", "provider"):
        if name in args:
            values[name] = getattr(args, name)
    if getattr(args, "start", None) is not None:
        values["start"] = _day(args.start)
    if getattr(args, "ranges", None) is not None:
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


def _cmd_path(args: argparse.Namespace, config: SystemConfig) -> int:
    """Where each strategy stands on the path from idea to live, and the marks that it is judged by."""

    def answer() -> dict[str, Any]:
        if args.version is not None and len(args.names) != 1:
            msg = "--version needs exactly one name"
            raise ValueError(msg)
        _record_criteria(config)
        paths = research_path.strategy_paths(config, args.names, args.version, implementations=_IMPLEMENTATIONS)
        changes = CriteriaLog(Path(config.storage.strategy_registry_db)).changes()
        return research_path.as_json(paths, criteria_of(config), changes)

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
