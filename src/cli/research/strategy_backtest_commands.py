"""The commands ``strategy-backtest`` and ``replay``: arguments, output, signals and exit codes."""

from __future__ import annotations

import json
import logging
import signal
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.backtest.strategy_runs import RunEvent, StrategyBacktestRequest, StrategyRun, replay_release, run_backtest
from src.cli.shared import _DOMAIN
from src.core.releases import ReleaseError, ReleaseStore
from src.core.traded_past import read_traded_past


if TYPE_CHECKING:
    import argparse
    from collections.abc import Callable, Iterator
    from datetime import date

    from src.core.config import SystemConfig


logger = logging.getLogger(__name__)

_IMPLEMENTATIONS = Path("src/strategy/implementations")
_EXIT_CODES = {"finished": 0, "failed": 1, "stopped": 3}
_SINGLE_OPTIONS = ("symbol", "params", "schedule", "start", "end", "initial_equity", "label")


def _cmd_strategy_backtest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run a strategy backtest. Returns 0 if it finished, 1 if it failed and 3 if it was stopped."""

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        run_backtest(
            _request(args), config, implementations=_IMPLEMENTATIONS, on_event=report, stop_requested=stop_requested
        )

    return _report(args, run)


def _cmd_replay(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run a release over the days that it traded in the account of *config*. Returns the same as a backtest."""

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        storage = config.storage
        release = ReleaseStore(Path(storage.strategy_registry_db)).get(args.name)
        past = read_traded_past(
            release.name,
            release.release_id,
            Path(storage.live_state_db),
            Path(storage.audit_db),
            base_currency=config.risk.base_currency,
            start=None if args.start is None else _day(args.start),
        )
        replay_release(release, past, config, on_event=report, stop_requested=stop_requested)

    return _report(args, run)


def _report(args: argparse.Namespace, run: Callable[[Callable[[RunEvent], None], Callable[[], bool]], None]) -> int:
    """Run it, print what it tells, and return the exit code."""
    ended = "failed"

    def report(event: RunEvent) -> None:
        nonlocal ended
        ended = event.kind
        if args.json:
            values = {name: value for name, value in asdict(event).items() if value is not None}
            line = json.dumps(values, default=str)
        else:
            line = event.text if event.kind != "failed" else f"failed: {event.text}"
        sys.stdout.write(line + "\n")
        sys.stdout.flush()

    try:
        with _stop_signals() as stop_requested:
            run(report, stop_requested)
    except (ValueError, OSError, sqlite3.Error, ReleaseError) as exc:
        logger.error("Strategy backtest not run or not saved: %s", exc, extra=_DOMAIN)
        report(RunEvent("failed", "", str(exc)))
    return _EXIT_CODES[ended]


def _request(args: argparse.Namespace) -> StrategyBacktestRequest:
    """The request from the file or the options. Raises ``ValueError`` or ``OSError``."""
    if args.request is not None:
        if extra := [name for name in _SINGLE_OPTIONS if getattr(args, name) is not None]:
            msg = f"--request cannot be combined with --{', --'.join(extra).replace('_', '-')}"
            raise ValueError(msg)
        return StrategyBacktestRequest.model_validate_json(Path(args.request).read_text(encoding="utf-8"))
    if args.start is None:
        msg = "--start is required"
        raise ValueError(msg)
    strategy = StrategyRun(
        name=args.strategy,
        symbol=args.symbol or "",
        schedule=args.schedule or "daily",
        parameters=_parameters(args.params),
    )
    return StrategyBacktestRequest(
        strategies=[strategy],
        start=_day(args.start),
        end=None if args.end is None else _day(args.end),
        initial_equity=args.initial_equity,
        label=args.label,
    )


def _parameters(text: str | None) -> dict[str, Any]:
    """Parameters from JSON, or from a file that holds it."""
    if text is None:
        return {}
    if not text.lstrip().startswith("{"):
        text = Path(text).read_text(encoding="utf-8")
    values = json.loads(text)
    if not isinstance(values, dict):
        msg = '--params must be a JSON object such as {"length": 20}'
        raise ValueError(msg)
    return values


def _day(text: str) -> date:
    if len(text) != 8 or not text.isdigit():  # noqa: PLR2004
        msg = f"{text!r} is not a date as YYYYMMDD"
        raise ValueError(msg)
    return datetime.strptime(text, "%Y%m%d").date()  # noqa: DTZ007


@contextmanager
def _stop_signals() -> Iterator[Callable[[], bool]]:
    """Turn Ctrl+C, and Ctrl+Break on Windows, into a request to stop.

    The handler only takes note, so no signal can interrupt the saving.
    """
    received: list[int] = []
    numbers = [signal.SIGINT]
    if hasattr(signal, "SIGBREAK"):
        numbers.append(signal.SIGBREAK)
    previous = {number: signal.signal(number, lambda number, _frame: received.append(number)) for number in numbers}
    try:
        yield lambda: bool(received)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
