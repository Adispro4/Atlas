"""Runs many sets of parameters of one built strategy over given days, on several processes (R64).

Each try is the strategy backtest itself, planned by ``plan_run()`` and traded as
a saved run is, but nothing is saved. The processes get the bars and rates that
the caller has read, so that all of them see the same.
"""

from __future__ import annotations

import json
import multiprocessing
import os
import signal
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.backtest.strategy_runs import StrategyBacktestRequest, StrategyRun, plan_run, result_rows, trade_plan
from src.core.errors import StrategyBacktestError


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import date
    from multiprocessing.synchronize import Event
    from typing import Literal, Self

    from src.backtest.strategy_runs import RunPlan, StoredSymbol
    from src.core.config import SystemConfig
    from src.core.currency import ExchangeRates


__all__: list[str] = ["Setup", "Tried", "Tries", "Try", "process_count", "run_try"]

_WAIT_SECONDS = 0.2


@dataclass(frozen=True)
class Setup:
    """What every try of a step has in common."""

    config: SystemConfig
    strategy: str
    file: str
    symbol: str
    schedule: Literal["daily", "weekly"]
    source: str
    code_hash: str
    provider: str
    symbols: Mapping[str, StoredSymbol]
    """All stored bars of the symbols that it trades or reads."""
    rates: ExchangeRates


@dataclass(frozen=True)
class Try:
    """One run to make."""

    label: str
    """Which one it is, for the reason if it fails."""
    parameters: Mapping[str, Any]
    start: date
    """It begins on exactly this day, without a position."""
    end: date
    with_days: bool = False


@dataclass(frozen=True)
class Tried:
    """What a try reached, after costs, in the base currency."""

    total_return: float
    sharpe: float
    """0 if it never traded."""
    max_drawdown: float
    trades: int
    """Closed ones."""
    days: tuple[tuple[date, float], ...] = ()
    """The return of each day, if it was asked for."""


def process_count(wanted: int | None) -> int:
    """One less than the cores of the computer, or *wanted* if that is less."""
    most = max(1, (os.cpu_count() or 1) - 1)
    return most if wanted is None else min(wanted, most)


def run_try(setup: Setup, one: Try, stop_requested: Callable[[], bool]) -> Tried | None:
    """Run one. ``None`` if it was stopped. Raises ``StrategyBacktestError`` or ``MissingRateError``."""
    if stop_requested():
        return None
    plan = _plan(setup, one)
    result = trade_plan(plan, setup.config, setup.rates, lambda _day: not stop_requested())
    if result.stopped:
        return None
    tables, _ = result_rows(plan, result)
    view = setup.config.risk.base_currency
    [row] = tables["backtest_strategies"]
    metrics = json.loads(row["metrics"])[view]
    for name in ("start_equity", "total_return", "max_drawdown"):
        if metrics[name] is None:
            msg = f"its {name.replace('_', ' ')} cannot be calculated"
            raise StrategyBacktestError(msg)

    days: list[tuple[date, float]] = []
    if one.with_days:
        before = metrics["start_equity"]
        curve = [item for item in tables["backtest_equity"] if item["strategy"] and item["currency"] == view]
        for day, item in zip([d for d in plan.days if d >= plan.first_day], curve, strict=True):
            if before <= 0:
                msg = f"its capital was lost before {day}, so that day has no return"
                raise StrategyBacktestError(msg)
            days.append((day, item["equity"] / before - 1))
            before = item["equity"]
    return Tried(
        total_return=metrics["total_return"],
        sharpe=metrics["sharpe"] or 0.0,
        max_drawdown=metrics["max_drawdown"],
        trades=len(result.trades),
        days=tuple(days),
    )


def _plan(setup: Setup, one: Try) -> RunPlan:
    request = StrategyBacktestRequest(
        strategies=[
            StrategyRun(
                name=setup.strategy,
                file=setup.file,
                symbol=setup.symbol,
                schedule=setup.schedule,
                parameters=dict(one.parameters),
            )
        ],
        start=one.start,
        end=one.end,
        provider=setup.provider,
    )
    plan = plan_run(
        request,
        setup.config,
        lambda _run: setup.source,
        load=lambda names, _root: {name: setup.symbols[name] for name in names},
        code_hash=setup.code_hash,
    )
    if (plan.first_day, plan.days[-1]) != (one.start, one.end):
        msg = (
            f"the stored daily bars do not allow a run from {one.start} to {one.end}: it could only go from "
            f"{plan.first_day} to {plan.days[-1]}. Download the missing prices"
        )
        raise StrategyBacktestError(msg)
    return plan


class Tries:
    """Runs tries, on *processes* if that is more than one. Use it as a context manager."""

    def __init__(self, setup: Setup, processes: int) -> None:
        self._setup = setup
        self.processes = processes
        self._pool: ProcessPoolExecutor | None = None
        self._stop: Event | None = None

    def __enter__(self) -> Self:
        if self.processes > 1:
            context = multiprocessing.get_context("spawn")  # as Windows does, on every system
            self._stop = context.Event()
            self._pool = ProcessPoolExecutor(
                self.processes, mp_context=context, initializer=_prepare, initargs=(self._setup, self._stop)
            )
        return self

    def __exit__(self, *_exc: object) -> None:
        if self._stop is not None:
            self._stop.set()  # what still runs ends after its current day
        if self._pool is not None:
            self._pool.shutdown(wait=True, cancel_futures=True)

    def run(
        self,
        tries: Sequence[Try],
        stop_requested: Callable[[], bool],
        on_done: Callable[[], None] = lambda: None,
    ) -> list[Tried] | None:
        """The results in the order of *tries*, or ``None`` if a stop was asked for.

        One that fails ends the step with ``StrategyBacktestError``, so that
        none is left out unseen.
        """
        if self._pool is None:
            results = []
            for one in tries:
                try:
                    done = run_try(self._setup, one, stop_requested)
                except Exception as exc:
                    raise _failed(one, f"{type(exc).__name__}: {exc}") from exc
                if done is None:
                    return None
                results.append(done)
                on_done()
            return results
        try:
            return self._run_on_processes(tries, stop_requested, on_done)
        except Exception:
            if stop_requested():  # Ctrl+C can end a process that is still starting
                return None
            raise

    def _run_on_processes(
        self, tries: Sequence[Try], stop_requested: Callable[[], bool], on_done: Callable[[], None]
    ) -> list[Tried] | None:
        assert self._pool is not None
        results: list[Tried | None] = [None] * len(tries)
        waiting = iter(enumerate(tries))
        running: dict[Future[Tried | str | None], int] = {}

        def submit() -> None:
            if (item := next(waiting, None)) is not None:
                assert self._pool is not None
                running[self._pool.submit(_run_here, item[1])] = item[0]

        for _ in range(self.processes):  # no more than can run, so that a stop leaves nothing queued
            submit()
        while running:
            finished, _ = wait(running, timeout=_WAIT_SECONDS, return_when=FIRST_COMPLETED)
            if stop_requested():
                return None
            for future in finished:
                number = running.pop(future)
                done = future.result()
                if isinstance(done, str):
                    raise _failed(tries[number], done)
                results[number] = done
                on_done()
                submit()
        return [done for done in results if done is not None]


def _failed(one: Try, reason: str) -> StrategyBacktestError:
    return StrategyBacktestError(f"the run with {one.label} failed: {reason}")


# ── In a process of the pool ─────────────────────────────────────────────

_loaded: dict[str, Any] = {}
"""What the initialiser keeps. Each process has its own, and serves one step."""


def _prepare(setup: Setup, stop: Event) -> None:
    for name in ("SIGINT", "SIGBREAK"):  # the caller stops the work
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), signal.SIG_IGN)
    _loaded.update(setup=setup, stop=stop)


def _run_here(one: Try) -> Tried | str | None:
    """The result, or why it failed, because not every exception can be handed back."""
    try:
        return run_try(_loaded["setup"], one, _loaded["stop"].is_set)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
