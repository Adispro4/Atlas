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

from src.backtest.strategy_runs import (
    RunEvent,
    RunStore,
    StrategyBacktestRequest,
    StrategyRun,
    replay_release,
    run_backtest,
)
from src.cli.shared import _DOMAIN
from src.core.definitions import DefinitionStore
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
_SINGLE_OPTIONS = (
    "symbol",
    "params",
    "schedule",
    "start",
    "end",
    "initial_equity",
    "label",
    "version",
    "created_by",
    "batch",
)


def _cmd_strategy_backtest(args: argparse.Namespace, config: SystemConfig) -> int:
    """Run a strategy backtest. Returns 0 if it finished, 1 if it failed and 3 if it was stopped."""

    def run(report: Callable[[RunEvent], None], stop_requested: Callable[[], bool]) -> None:
        run_backtest(
            _filled(_request(args), config),
            config,
            implementations=_IMPLEMENTATIONS,
            on_event=report,
            stop_requested=stop_requested,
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
        run_id = replay_release(release, past, config, on_event=report, stop_requested=stop_requested)
        if args.only_newest:
            _delete_earlier(Path(storage.strategy_registry_db), run_id)

    return _report(args, run)


def _delete_earlier(database: Path, run_id: str) -> None:
    """The replay is saved whatever happens here, so a failure is only logged."""
    try:
        RunStore(database).delete_earlier_replays(run_id)
    except sqlite3.Error as exc:
        logger.warning("Earlier replays were not deleted: %s", exc, extra=_DOMAIN)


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
    values = {"name": args.strategy, "symbol": args.symbol, "schedule": args.schedule, "version": args.version}
    strategy = StrategyRun(
        parameters=_parameters(args.params), **{name: value for name, value in values.items() if value is not None}
    )
    return StrategyBacktestRequest(
        strategies=[strategy],
        start=_day(args.start),
        end=None if args.end is None else _day(args.end),
        initial_equity=args.initial_equity,
        label=args.label,
        created_by=args.created_by or "operator",
        batch=args.batch,
    )


def _filled(request: StrategyBacktestRequest, config: SystemConfig) -> StrategyBacktestRequest:
    """*request* with what is stored about the strategies that were built from components.

    An entry needs only the name of such a strategy, and a version if it is not
    the newest. A parameter that the entry gives replaces the stored one, which
    is how a search tries others. Raises ``ValueError`` or ``sqlite3.Error``.
    """
    store = DefinitionStore(Path(config.storage.strategy_registry_db))
    strategies = []
    for wanted in request.strategies:
        if wanted.file is not None or (_IMPLEMENTATIONS / f"{wanted.name}.py").exists():
            if wanted.version is not None:
                msg = f"{wanted.name} is written as code, so it has no versions to choose from"
                raise ValueError(msg)
            strategies.append(wanted)
            continue
        stored = store.get(wanted.name, wanted.version)
        if stored is None:
            if wanted.version is not None:
                msg = f"unknown strategy {wanted.name}, version {wanted.version}: no such version was saved"
                raise ValueError(msg)
            strategies.append(wanted)  # the run fails with the reason, and is saved like any other
            continue
        for field in ("symbol", "schedule"):
            if field in wanted.model_fields_set and getattr(wanted, field) != getattr(stored, field):
                msg = f"{wanted.name} was built for {field} {getattr(stored, field) or 'none'}. Save a version to change it"
                raise ValueError(msg)
        parameters = {**stored.definition, **wanted.parameters}
        strategies.append(
            wanted.model_copy(
                update={
                    "file": stored.file,
                    # Other parameters are no longer that version.
                    "version": stored.version if parameters == stored.definition else None,
                    "symbol": stored.symbol,
                    "schedule": stored.schedule,
                    "parameters": parameters,
                }
            )
        )
    return request.model_copy(update={"strategies": strategies})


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
