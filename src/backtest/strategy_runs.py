"""Runs the strategy backtest on stored data and saves what it found.

The tables are in ``strategy_registry.sqlite``. Section 5b of
``docs/specs/strategy-backtest/spec.md`` describes them.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import math
import re
import secrets
import shutil
import sqlite3
import subprocess  # noqa: TID251 - asks git for the code version of a research run
import time
from bisect import bisect_left, bisect_right
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.backtest.holding import cash_growth, holding_values, portfolio_values
from src.backtest.metrics import MetricsCalculator
from src.backtest.sessions import all_days, sessions_of
from src.backtest.strategy_backtest import StrategyBacktester, TradedStrategy, market_of_strategy
from src.core.backtest_results import BacktestStore
from src.core.bar_checks import usable_bars
from src.core.config import ExecutionConfig, SystemConfig
from src.core.const import EXTRA_BARS, NAME_MAX_LENGTH, NAME_PATTERN, RTH_MINUTES_PER_DAY, SYMBOL_PATTERN
from src.core.currency import VIEW_CURRENCIES, MissingRateError
from src.core.errors import StrategyBacktestError
from src.core.precision import to_execution_decimal
from src.core.releases import ReleaseError, TestedForm, brackets_of, shared_code_hash, trade_settings
from src.core.research_store import ResearchPeriods, first_unseen_day
from src.data.historical.accepted_jumps import read_accepted_jumps
from src.data.historical.exchange_rates import load_rates
from src.data.historical.metadata import MetadataIndex
from src.data.historical.parquet_store import ParquetStore
from src.data.historical.providers import IBKR, check_provider, provider_root
from src.strategy.base_universe import BaseUniverseStrategy
from src.strategy.parameters import ParameterError, build_strategy
from src.strategy.validation_gate import load_strategy_source


if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping, Sequence

    from src.backtest.simulated_account import ClosedTrade, StrategyDay
    from src.backtest.strategy_backtest import StrategyBacktestResult
    from src.core.currency import ExchangeRates
    from src.core.markets import Market
    from src.core.releases import Release
    from src.core.traded_past import TradedPast
    from src.strategy.base import BaseStrategy


__all__: list[str] = [
    "Repeat",
    "RunEvent",
    "RunPlan",
    "RunStore",
    "StoredSymbol",
    "StrategyBacktestRequest",
    "StrategyRun",
    "code_version_of_atlas",
    "first_unseen_of",
    "holding_curve",
    "load_symbols",
    "period_figures",
    "plan_run",
    "repeat",
    "repeat_run",
    "replay_release",
    "result_rows",
    "run_backtest",
    "run_settings",
    "stored_rates",
    "tested_form",
    "trade_plan",
]

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_SEC_TYPE = "STK"
_BAR_SIZE = "1 day"
_TIMEOUT_SECONDS = 5.0
_PROGRESS_SECONDS = 1.0
_ZERO = Decimal(0)
_COMPARISON_FIGURES = ("total_return", "cagr", "sharpe", "max_drawdown")

_TABLES = """
CREATE TABLE IF NOT EXISTS backtest_runs (
    run_id TEXT PRIMARY KEY, label TEXT, status TEXT NOT NULL, error TEXT, notices TEXT,
    created_at TEXT NOT NULL, finished_at TEXT, progress_day TEXT, first_day TEXT, last_day TEXT,
    code_version TEXT, request TEXT NOT NULL, settings TEXT NOT NULL, initial_equity REAL, metrics TEXT,
    loss_limit_day TEXT, kill_switch_day TEXT, release_id TEXT
);
CREATE TABLE IF NOT EXISTS backtest_strategies (
    run_id TEXT, position INTEGER, strategy TEXT, kind TEXT, source_hash TEXT, parameters TEXT, symbols TEXT,
    extra_symbols TEXT, schedule TEXT, weight REAL, metrics TEXT, form TEXT, fingerprint TEXT,
    PRIMARY KEY (run_id, position)
);
CREATE TABLE IF NOT EXISTS backtest_symbols (
    run_id TEXT, symbol TEXT, provider TEXT, first_bar TEXT, last_bar TEXT, data_hash TEXT,
    PRIMARY KEY (run_id, symbol)
);
CREATE TABLE IF NOT EXISTS backtest_equity (
    run_id TEXT, day TEXT, strategy TEXT, currency TEXT, equity REAL, cost REAL, exposure REAL,
    price_pnl REAL, currency_pnl REAL, commission REAL, PRIMARY KEY (run_id, strategy, currency, day)
);
CREATE TABLE IF NOT EXISTS backtest_trades (
    run_id TEXT, number INTEGER, strategy TEXT, symbol TEXT, side TEXT, quantity REAL, price_currency TEXT,
    entry_day TEXT, entry_price REAL, exit_day TEXT, exit_price REAL, exit_reason TEXT, commission REAL,
    price_pnl_gbp REAL, currency_pnl_gbp REAL, commission_gbp REAL,
    price_pnl_usd REAL, currency_pnl_usd REAL, commission_usd REAL, PRIMARY KEY (run_id, number)
);
CREATE TABLE IF NOT EXISTS backtest_signals (
    run_id TEXT, number INTEGER, day TEXT, strategy TEXT, symbol TEXT, signal INTEGER, wanted REAL,
    last_close REAL, outcome TEXT, reason TEXT, PRIMARY KEY (run_id, number)
);
CREATE TABLE IF NOT EXISTS backtest_orders (
    run_id TEXT, signal_number INTEGER, number INTEGER, action TEXT, order_type TEXT, good_for TEXT,
    quantity REAL, limit_price REAL, stop_price REAL, target_price REAL, exit_reason TEXT, refused TEXT,
    filled_quantity REAL, fill_price REAL, entry_stop_price REAL, PRIMARY KEY (run_id, signal_number, number)
);
CREATE TABLE IF NOT EXISTS backtest_positions (
    run_id TEXT, strategy TEXT, symbol TEXT, quantity REAL, entry_price REAL,
    PRIMARY KEY (run_id, strategy, symbol)
);
CREATE TABLE IF NOT EXISTS backtest_holding (
    run_id TEXT, strategy TEXT, day TEXT, currency TEXT, value REAL, PRIMARY KEY (run_id, strategy, currency, day)
);
CREATE TABLE IF NOT EXISTS backtest_holding_figures (
    run_id TEXT, strategy TEXT, currency TEXT, holding TEXT NOT NULL, cash TEXT NOT NULL,
    PRIMARY KEY (run_id, strategy, currency)
);
CREATE TABLE IF NOT EXISTS backtest_findings (
    run_id TEXT, symbol TEXT, day TEXT, kind TEXT, text TEXT, PRIMARY KEY (run_id, symbol, day, kind)
);
"""


_RUN_TABLES = tuple(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _TABLES))
"""Every table that holds rows of a run."""


class StrategyRun(BaseModel):
    """One strategy of a run."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    """Name of the strategy, and of its file if ``file`` does not say otherwise."""
    file: str | None = None
    """File in ``src/strategy/implementations``, without ``.py``. All strategies built from components share one."""
    version: int | None = Field(default=None, ge=1)
    """Version of a strategy built from components. ``parameters`` hold what it says."""
    symbol: str = ""
    """Empty for a universe strategy, which names its own symbols."""
    schedule: Literal["daily", "weekly"] = "daily"
    """Of a single-symbol strategy."""
    weight: float = Field(default=1.0, gt=0, le=1)
    parameters: dict[str, Any] = Field(default_factory=dict)
    """Checked by the ``Parameters`` model of the strategy. What is left out has its default."""
    combinations_tried: int = Field(default=1, ge=1)
    """How many sets of parameters were compared to find these. Given by the search that found them."""

    @field_validator("name", "file")
    @classmethod
    def _check_name(cls, value: str | None) -> str | None:
        if value is not None and (len(value) > NAME_MAX_LENGTH or not NAME_PATTERN.fullmatch(value)):
            msg = f"{value!r} is not a valid strategy name"
            raise ValueError(msg)
        return value

    @field_validator("symbol")
    @classmethod
    def _check_symbol(cls, value: str) -> str:
        if value and not SYMBOL_PATTERN.match(value):
            msg = f"{value!r} is not a valid symbol"
            raise ValueError(msg)
        return value


class StrategyBacktestRequest(BaseModel):
    """What to test."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    strategies: list[StrategyRun] = Field(min_length=1)
    start: date
    end: date | None = None
    """``None``: up to the newest stored bar."""
    initial_equity: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    """In the base currency. ``None``: ``risk.initial_equity``."""
    label: str | None = None
    created_by: str = Field(default="operator", min_length=1, max_length=100)
    """Who asked for it."""
    batch: str | None = Field(default=None, min_length=1, max_length=100)
    """Name of the batch of ideas that it belongs to."""
    unseen_from: date | None = None
    """First day that was not looked at while the strategies were developed."""
    develop: bool = False
    """Stop before the days that are kept aside for the check on unseen data."""
    provider: str = IBKR
    """Whose prices the symbols have. Exchange rates are always IBKR's."""

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, value: str) -> str:
        return check_provider(value)

    @model_validator(mode="after")
    def _check_dates(self) -> StrategyBacktestRequest:
        if self.end is not None and self.end < self.start:
            msg = f"the end {self.end} is before the start {self.start}"
            raise ValueError(msg)
        return self


@dataclass(frozen=True)
class RunEvent:
    """What a run has to tell while it goes."""

    kind: Literal["started", "notice", "progress", "finished", "failed", "stopped"]
    run_id: str
    text: str
    day: date | None = None
    share: float | None = None
    """Part of the days that are done, 0 to 1."""


@dataclass(frozen=True)
class StoredSymbol:
    """The bars of one symbol and where they came from."""

    bars: pd.DataFrame
    provider: str
    currency: str


@dataclass(frozen=True)
class RunPlan:
    """What goes into a run, worked out from the request and the stored data."""

    strategies: list[TradedStrategy]
    forms: list[TestedForm]
    """The exact form of each strategy, in the same order."""
    symbols: dict[str, StoredSymbol]
    sessions: dict[str, list[date]]
    """Of the market of each symbol, by name, from the first day of its bars to the last day of the run."""
    first_day: date
    initial_equity: Decimal
    """In the base currency."""
    notices: list[str]
    markets: frozenset[str]
    """Those in which the strategies trade. Of the others they only read symbols."""
    past: TradedPast | None = None
    """What the account did on the same days, if the run goes over the days that a release traded."""

    @property
    def days(self) -> list[date]:
        """Every day on which one of the markets was open in which the strategies trade."""
        return all_days({name: own for name, own in self.sessions.items() if name in self.markets})


class RunStore:
    """The saved runs."""

    def __init__(self, database: Path) -> None:
        self._database = database
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as connection:
            connection.executescript(_TABLES)
            columns = {row[1] for row in connection.execute("PRAGMA table_info(backtest_orders)")}
            if "entry_stop_price" not in columns:  # a database from before stop entries
                with contextlib.suppress(sqlite3.OperationalError):  # another process has just added it
                    connection.execute("ALTER TABLE backtest_orders ADD COLUMN entry_stop_price REAL")

    def begin(self, request: StrategyBacktestRequest, settings: dict[str, Any], release_id: str | None = None) -> str:
        """Save a new run as running and return its ID."""
        run_id = secrets.token_hex(6)
        row = {
            "run_id": run_id,
            "label": request.label,
            "status": "running",
            "created_at": datetime.now(UTC).isoformat(),
            "code_version": code_version_of_atlas(),
            "request": request.model_dump_json(),
            "settings": json.dumps(settings, sort_keys=True),
            "release_id": release_id,
        }
        with closing(self._connect()) as connection, connection:
            _insert(connection, "backtest_runs", [row])
        return run_id

    def progress(self, run_id: str, day: date) -> None:
        """Save how far the run is."""
        with closing(self._connect()) as connection, connection:
            connection.execute("UPDATE backtest_runs SET progress_day = ? WHERE run_id = ?", (day.isoformat(), run_id))

    def finish(
        self,
        run_id: str,
        plan: RunPlan,
        result: StrategyBacktestResult,
        *,
        notices: Sequence[str] = (),
        compare_with: tuple[ExchangeRates, float] | None = None,
    ) -> None:
        """Save the results and mark the run as finished, all or nothing.

        *notices* are saved after those of the plan. *compare_with* holds the exchange rates and the interest on cash. With
        it, the comparison with holding is saved too.
        """
        tables, metrics = result_rows(plan, result)
        if compare_with is not None:
            tables |= _holding_rows(plan, tables, metrics, *compare_with)
        last_day = plan.days[-1].isoformat()
        with closing(self._connect()) as connection, connection:
            for table, rows in tables.items():
                _insert(connection, table, [{"run_id": run_id} | row for row in rows])
            connection.execute(
                "UPDATE backtest_runs SET status = 'finished', finished_at = ?, notices = ?, progress_day = ?, "
                "first_day = ?, last_day = ?, initial_equity = ?, metrics = ?, loss_limit_day = ?, "
                "kill_switch_day = ? WHERE run_id = ?",
                (
                    datetime.now(UTC).isoformat(),
                    json.dumps([*plan.notices, *notices]),
                    last_day,
                    plan.first_day.isoformat(),
                    last_day,
                    float(plan.initial_equity),
                    metrics,
                    _iso(result.loss_limit_day),
                    _iso(result.kill_switch_day),
                    run_id,
                ),
            )

    def close(self, run_id: str, status: Literal["failed", "stopped"], error: str | None = None) -> None:
        """Mark a run without results."""
        with closing(self._connect()) as connection, connection:
            connection.execute(
                "UPDATE backtest_runs SET status = ?, error = ?, finished_at = ? WHERE run_id = ?",
                (status, error, datetime.now(UTC).isoformat(), run_id),
            )

    def delete_earlier_replays(self, run_id: str) -> int:
        """Delete the replays of the same release that ended before the finished replay *run_id*.

        A backtest that is no replay, a reference run and the run behind a release
        are never deleted. All or nothing. Returns how many runs went.
        """
        with closing(self._connect()) as connection, connection:
            found = connection.execute(
                "SELECT release_id, created_at FROM backtest_runs "
                "WHERE run_id = ? AND status = 'finished' AND release_id IS NOT NULL",
                (run_id,),
            ).fetchone()
            if found is None:
                return 0
            tables = {name for (name,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            kept: set[str] = set()
            for table in ("backtest_references", "strategy_releases"):
                if table in tables:
                    kept.update(row[0] for row in connection.execute(f"SELECT run_id FROM {table}"))  # noqa: S608
            old = [
                (other,)
                for (other,) in connection.execute(
                    "SELECT run_id FROM backtest_runs WHERE release_id = ? AND run_id != ? AND created_at <= ? "
                    "AND status IN ('finished', 'failed', 'stopped')",
                    (found[0], run_id, found[1]),
                )
                if other not in kept
            ]
            for table in _RUN_TABLES:
                connection.executemany(f"DELETE FROM {table} WHERE run_id = ?", old)  # noqa: S608 — fixed names
        return len(old)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._database, timeout=_TIMEOUT_SECONDS)


def run_backtest(
    request: StrategyBacktestRequest,
    config: SystemConfig,
    *,
    implementations: Path,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Run and save one backtest, and return its ID. The last event says how it ended.

    Raises ``sqlite3.Error`` or ``OSError`` only if the run cannot be saved at all.
    """

    first_unseen = first_unseen_of(config, [item.name for item in request.strategies])

    def plan() -> RunPlan:
        return plan_run(
            request,
            config,
            source_reader(implementations),
            first_unseen=first_unseen if request.develop else None,
        )

    return _run_and_save(request, config, plan, on_event, stop_requested)


def first_unseen_of(config: SystemConfig, names: Sequence[str]) -> Callable[[Sequence[date]], date]:
    """The first day that the strategies must not reach while they are developed, for ``plan_run()``.

    For a strategy without one it is set from the sessions that it is given.
    """
    periods = ResearchPeriods(Path(config.storage.strategy_registry_db))

    def first_unseen(sessions: Sequence[date]) -> date:
        # The day is fixed at the first run, so that later runs cannot reveal more.
        return min(
            periods.unseen_from(name) or periods.set(name, first_unseen_day(sessions, config.backtest.oos_split_ratio))
            for name in names
        )

    return first_unseen


def run_settings(config: SystemConfig) -> dict[str, Any]:
    """The settings that are saved with a run or a step."""
    return config.model_dump(mode="json", include={"risk", "execution", "backtest", "data"})


def replay_release(
    release: Release,
    past: TradedPast,
    config: SystemConfig,
    *,
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
) -> str:
    """Run *release* over the days that it traded, and save that like a backtest, with the ID of the release.

    It begins with the position of the account, has the capital of each day,
    and carries the name of the release. So its signals, orders and trades
    can be compared with what the account did. It ends with the newest stored
    bar. ``run_backtest()`` says more.
    """
    form = release.form
    first = past.terms[past.start]
    brackets = {} if form.brackets is None else {release.name: form.brackets}
    execution = ExecutionConfig.model_validate(config.execution.model_dump() | {"universe_bracket_overrides": brackets})
    config = config.model_copy(update={"execution": execution})
    single = form.kind == "single"
    request = StrategyBacktestRequest(
        strategies=[
            StrategyRun(
                name=form.strategy,
                symbol=form.symbols[0] if single else "",
                schedule=form.schedule if single else "daily",  # type: ignore[arg-type]  # checked when it runs
                weight=min(float(first.capital / first.account_equity), 1.0),
                parameters=dict(form.parameters),
            )
        ],
        start=past.start,
        label=f"{release.name} as traded",
    )

    def plan() -> RunPlan:
        made = plan_run(request, config, lambda _run: form.source)
        if made.first_day != past.start:
            msg = (
                f"{release.name} first traded on {past.start}, but the stored daily bars allow a start on "
                f"{made.first_day} only. Download earlier data with `research.py download`"
            )
            raise StrategyBacktestError(msg)
        return replace(
            made,
            strategies=[replace(item, release=release.name) for item in made.strategies],
            forms=[form],
            initial_equity=first.account_equity,
            past=past,
        )

    return _run_and_save(request, config, plan, on_event, stop_requested, release.release_id)


def _run_and_save(
    request: StrategyBacktestRequest,
    config: SystemConfig,
    make_plan: Callable[[], RunPlan],
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
    release_id: str | None = None,
) -> str:
    store = RunStore(Path(config.storage.strategy_registry_db))
    run_id = store.begin(request, run_settings(config), release_id)
    try:
        on_event(RunEvent("started", run_id, f"run {run_id} started"))
        finished = _run(run_id, config, store, make_plan, on_event, stop_requested, compare=release_id is None)
    except (StrategyBacktestError, MissingRateError) as exc:
        text = str(exc)
        if isinstance(exc, MissingRateError):
            text += f". Download them with `research.py rates --start {request.start - timedelta(days=30):%Y%m%d}`"
        logger.error("Backtest %s failed: %s", run_id, text, extra=_DOMAIN)
        store.close(run_id, "failed", text)
        on_event(RunEvent("failed", run_id, text))
    except Exception as exc:
        logger.exception("Backtest %s failed", run_id, extra=_DOMAIN)
        text = f"{type(exc).__name__}: {exc}"
        store.close(run_id, "failed", text)
        on_event(RunEvent("failed", run_id, text))
    except BaseException as exc:
        store.close(run_id, "failed", type(exc).__name__)
        raise
    else:
        if finished:
            on_event(RunEvent("finished", run_id, f"run {run_id} finished"))
        else:
            on_event(RunEvent("stopped", run_id, f"run {run_id} stopped"))
    return run_id


def _run(
    run_id: str,
    config: SystemConfig,
    store: RunStore,
    make_plan: Callable[[], RunPlan],
    on_event: Callable[[RunEvent], None],
    stop_requested: Callable[[], bool],
    *,
    compare: bool,
) -> bool:
    """Plan, trade and save. ``False`` if the run was stopped."""
    rates = stored_rates(config)
    plan = make_plan()
    for notice in plan.notices:
        on_event(RunEvent("notice", run_id, notice))
    if stop_requested():
        store.close(run_id, "stopped")
        return False

    days = [day for day in plan.days if day >= plan.first_day]
    numbers = {day: number for number, day in enumerate(days, start=1)}
    reported = -math.inf

    def on_day(day: date) -> bool:
        nonlocal reported
        stop = stop_requested()
        if stop or time.monotonic() - reported >= _PROGRESS_SECONDS:
            reported = time.monotonic()
            store.progress(run_id, day)
            share = numbers[day] / len(days)
            on_event(RunEvent("progress", run_id, f"{day}: {share:.0%}", day, share))
        return not stop

    result = trade_plan(plan, config, rates, on_day)
    if result.stopped:
        store.close(run_id, "stopped")
        return False
    notices = _limited(result, config)
    for notice in notices:
        on_event(RunEvent("notice", run_id, notice))
    cash = (rates, config.backtest.cash_rate_pct) if compare else None
    store.finish(run_id, plan, result, notices=notices, compare_with=cash)
    return True


def _limited(result: StrategyBacktestResult, config: SystemConfig) -> list[str]:
    """Which strategies were often held smaller than their own size by the limits of the config, one line for each."""
    risk = config.risk
    amount = min(risk.per_strategy_max_notional, risk.max_position_size)
    return [
        f"the size limits of the config made {count} of {result.entries[name]} entries of {name} smaller: one order "
        f"has at most {risk.per_strategy_max_contracts:,} shares and {risk.base_currency} {amount:,g}"
        for name, count in sorted(result.shortened.items())
    ]


def _views(config: SystemConfig) -> tuple[str, ...]:
    """The currencies to report in, the base currency of the account first."""
    base = config.risk.base_currency
    return (base, *(view for view in VIEW_CURRENCIES if view != base))


def trade_plan(
    plan: RunPlan, config: SystemConfig, rates: ExchangeRates, on_day: Callable[[date], bool] | None = None
) -> StrategyBacktestResult:
    tester = StrategyBacktester(config, rates, initial_equity=plan.initial_equity, currencies=_views(config))
    return tester.run(
        plan.strategies,
        {symbol: data.bars for symbol, data in plan.symbols.items()},
        plan.sessions,
        plan.first_day,
        on_progress=on_day,
        price_currencies={symbol: data.currency for symbol, data in plan.symbols.items()},
        accepted_jumps=read_accepted_jumps(Path(config.storage.strategy_registry_db)),
        past=plan.past,
    )


# ── Repeating a saved run ────────────────────────────────────────────────


@dataclass(frozen=True)
class Repeat:
    """A saved run beside the same run of today. Each table holds its rows by its name."""

    saved: dict[str, list[dict[str, Any]]]
    today: dict[str, list[dict[str, Any]]]
    saved_metrics: dict[str, Any]
    """Of the portfolio, by currency."""
    metrics: dict[str, Any]
    changed_prices: list[str]
    """Symbols whose stored prices are no longer those of the run."""
    same_days: bool
    new_entry_limits: bool
    """Whether a limit on the price of entries has changed."""


def repeat(run_id: str, config: SystemConfig) -> Repeat:
    """Run a saved backtest again with today's code and prices.

    Every strategy is taken from the saved run, not from its file. Costs,
    limits and capital are those of the run. The settings that decide trades
    are today's. Nothing is saved. Raises ``StrategyBacktestError`` or
    ``MissingRateError`` if the run cannot be repeated.
    """
    database = Path(config.storage.strategy_registry_db)
    with closing(sqlite3.connect(database, timeout=_TIMEOUT_SECONDS)) as connection:
        connection.row_factory = sqlite3.Row
        run = connection.execute(
            "SELECT * FROM backtest_runs WHERE run_id = ? AND status = 'finished' AND release_id IS NULL", (run_id,)
        ).fetchone()
        if run is None:
            msg = f"there is no finished run {run_id}"
            raise StrategyBacktestError(msg)
        rows = connection.execute("SELECT strategy, form FROM backtest_strategies WHERE run_id = ?", (run_id,))
        forms = {row["strategy"]: TestedForm.from_json(row["form"]) for row in rows}
        rows = connection.execute("SELECT symbol, data_hash FROM backtest_symbols WHERE run_id = ?", (run_id,))
        data_hashes = {row["symbol"]: row["data_hash"] for row in rows}
        saved = {
            table: [dict(row) for row in connection.execute(f"SELECT * FROM {table} WHERE run_id = ?", (run_id,))]  # noqa: S608
            for table in ("backtest_signals", "backtest_orders", "backtest_trades", "backtest_equity")
        }

    request = StrategyBacktestRequest.model_validate_json(run["request"]).model_copy(
        update={
            "start": date.fromisoformat(run["first_day"]),
            "end": date.fromisoformat(run["last_day"]),
        }
    )
    then = _settings_of(json.loads(run["settings"]), config)
    rates = stored_rates(config)
    plan = plan_run(request, then, lambda run: forms[run.name].source)
    tables, metrics = result_rows(plan, trade_plan(plan, then, rates))
    limits_then, limits_today = json.loads(run["settings"])["risk"], then.risk.model_dump(mode="json")
    return Repeat(
        saved=saved,
        today={table: tables[table] for table in saved},
        saved_metrics=json.loads(run["metrics"]),
        metrics=json.loads(metrics),
        changed_prices=[s for s, data in plan.symbols.items() if _data_hash(data) != data_hashes.get(s)],
        same_days=plan.first_day == request.start and plan.days[-1] == request.end,
        new_entry_limits=any(limits_then.get(name) != limits_today[name] for name in _ENTRY_LIMITS),
    )


def repeat_run(run_id: str, strategy: str, config: SystemConfig) -> str | None:
    """Repeat a saved backtest, and compare what *strategy* did.

    Returns the first difference, or ``None`` if there is none. Raises
    ``StrategyBacktestError`` if the run cannot be repeated on the same prices.
    """
    again = repeat(run_id, config)
    if again.changed_prices or not again.same_days:
        of = f" of {', '.join(again.changed_prices)}" if again.changed_prices else ""
        msg = f"the stored prices{of} have changed since run {run_id}"
        raise StrategyBacktestError(msg)
    if again.new_entry_limits:
        # A new limit moves the price of every entry. What counts is whether that changes a fill.
        for row in [*again.saved["backtest_orders"], *again.today["backtest_orders"]]:
            del row["limit_price"]
            if row["order_type"] == "STP":
                row["order_type"] = "STP LMT"
    return _first_difference(again.saved, again.today, strategy)


def _settings_of(saved: dict[str, Any], config: SystemConfig) -> SystemConfig:
    """The settings of a run, with today's values of those that belong to the form of a strategy."""
    today = config.model_dump(mode="json")
    for name in (*_ENTRY_LIMITS, "plain_stop_reserve_pct"):
        saved["risk"][name] = today["risk"][name]
    for name in ("weekly_rebalance_day", "min_fresh_data_pct"):
        saved["execution"][name] = today["execution"][name]
    saved["data"] = today["data"]
    return SystemConfig.model_validate(today | saved)


def _first_difference(
    before: dict[str, list[dict[str, Any]]], after: dict[str, list[dict[str, Any]]], strategy: str
) -> str | None:
    """The first thing that *strategy* did differently, in words."""
    for what, old, new in zip(_COMPARED, _deeds(before, strategy), _deeds(after, strategy), strict=True):
        for one, other in zip(old, new, strict=False):
            for column, value in one.items():
                if not _same(value, other[column]):
                    return f"{what} of {one['day']}: {column} was {value} and is {other[column]}"
        if len(old) != len(new):
            return f"it had {len(old)} {what}s and has {len(new)}"
    return None


_ENTRY_LIMITS = ("entry_collar_pct", "entry_stop_limit_pct")
_COMPARED = ("signal", "order", "trade", "daily value")


def _deeds(tables: dict[str, list[dict[str, Any]]], strategy: str) -> list[list[dict[str, Any]]]:
    """Signals, orders, trades and daily values of *strategy*, without numbers and wording that may change."""
    signals = {row["number"]: row for row in tables["backtest_signals"] if row["strategy"] == strategy}
    orders = [
        {"day": signals[row["signal_number"]]["day"]} | row | {"refused": row["refused"] is not None}
        for row in tables["backtest_orders"]
        if row["signal_number"] in signals
    ]
    trades = [{"day": row["exit_day"]} | row for row in tables["backtest_trades"] if row["strategy"] == strategy]
    equity = [row for row in tables["backtest_equity"] if row["strategy"] == strategy]
    ignored = {"run_id", "number", "signal_number", "reason"}
    return [
        [{column: value for column, value in row.items() if column not in ignored} for row in rows]
        for rows in (
            [signals[number] for number in sorted(signals)],
            sorted(orders, key=lambda row: (row["signal_number"], row["number"])),
            sorted(trades, key=lambda row: row["number"]),
            sorted(equity, key=lambda row: (row["day"], row["currency"])),
        )
    ]


def _same(one: object, other: object) -> bool:
    if isinstance(one, float) and isinstance(other, float):
        return math.isclose(one, other, rel_tol=1e-9, abs_tol=1e-6)
    return one == other


# ── Planning ─────────────────────────────────────────────────────────────


def plan_run(
    request: StrategyBacktestRequest,
    config: SystemConfig,
    read_source: Callable[[StrategyRun], str],
    *,
    load: Callable[[Sequence[str], Path], dict[str, StoredSymbol]] | None = None,
    first_unseen: Callable[[Sequence[date]], date] | None = None,
    code_hash: str | None = None,
) -> RunPlan:
    """What goes into the run of *request*.

    *load* replaces ``load_symbols()``, for one that remembers the bars.
    *first_unseen* gets the sessions from the start to the newest bar, and the
    run ends before the day that it returns. *code_hash* is that of the source, if
    the caller has it already, because working it out takes longer than a short
    run. Raises ``StrategyBacktestError`` or ``MissingRateError``.
    """
    strategies: list[TradedStrategy] = []
    forms: list[TestedForm] = []
    for wanted in request.strategies:
        source = read_source(wanted)
        item = _load_strategy(wanted, source)
        strategies.append(item)
        forms.append(_form_of(item, source, config, code_hash))

    today = datetime.now(UTC).date()
    symbols_read = sorted({s for item in strategies for s in [*item.symbols, *item.extra_symbols]})
    root = provider_root(Path(config.storage.historical_data_path).resolve(), request.provider)
    stored = (load or load_symbols)(symbols_read, root)
    bar_days = {
        symbol: [day for day in _days(usable_bars(data.bars)) if day < today] for symbol, data in stored.items()
    }
    _check_bars(bar_days, request.provider)
    newest_allowed = today - timedelta(days=1)
    traded = {symbol for item in strategies for symbol in item.symbols}
    have_bars = {day for symbol in traded for day in bar_days[symbol]}
    markets = {market_of_strategy(item, config.execution) for item in strategies}
    read = {config.execution.market_of(symbol) for symbol in symbols_read}
    kept_aside = None
    if first_unseen is not None:
        kept_aside = _kept_aside(request.start, min(max(have_bars), newest_allowed), markets, first_unseen)
        newest_allowed = min(newest_allowed, kept_aside - timedelta(days=1))
    wanted_end = min(request.end or newest_allowed, newest_allowed)
    oldest = min(request.start, *(days[0] for days in bar_days.values()))
    sessions: dict[str, list[date]] = {
        market.name: sessions_of(market, oldest, wanted_end) for market in markets | read
    }
    days = all_days({market.name: sessions[market.name] for market in markets})
    last = next((i for i in range(len(days) - 1, -1, -1) if days[i] in have_bars), -1)
    days, after = days[: last + 1], days[last + 1 :]
    sessions = {name: own[: bisect_right(own, days[-1])] if days else [] for name, own in sessions.items()}

    warmup = max(item.strategy.min_warmup_bars for item in strategies) + EXTRA_BARS
    requested = bisect_left(days, request.start)
    first = next(
        (
            i
            for i in range(max(requested, 1), len(days))
            if _warmed_up(strategies, bar_days, sessions, warmup, days[i], config)
        ),
        None,
    )
    if first is None:
        msg = (
            f"no session from {request.start} to {wanted_end} has enough daily bars before it for the warm-up. "
            "Download earlier data with `research.py download`"
        )
        raise StrategyBacktestError(msg)

    notices = []
    if first > requested:
        notices.append(f"starts on {days[first]}, not {days[requested]}: not enough daily bars before")
    if kept_aside is not None and (request.end is None or request.end >= kept_aside):
        notices.append(f"ends on {days[-1]}: the days from {kept_aside} are kept aside for the check on unseen data")
    elif request.end is not None and (after or request.end > newest_allowed):
        notices.append(f"ends on {days[-1]}, not {request.end}: there are no later daily bars of finished days")

    sessions = {name: own[max(bisect_left(own, days[first]) - warmup, 0) :] for name, own in sessions.items()}
    symbols = {
        symbol: _between(data, sessions[config.execution.market_of(symbol).name][0], days[-1])
        for symbol, data in stored.items()
    }

    if request.initial_equity is not None:
        initial_equity = to_execution_decimal(request.initial_equity)
    else:
        initial_equity = to_execution_decimal(config.risk.initial_equity)
    return RunPlan(
        strategies=strategies,
        forms=forms,
        symbols=symbols,
        sessions=sessions,
        markets=frozenset(market.name for market in markets),
        first_day=days[first],
        initial_equity=initial_equity,
        notices=notices,
    )


def _between(data: StoredSymbol, first: date, last: date) -> StoredSymbol:
    kept = data.bars[[first <= day <= last for day in _days(data.bars)]]
    return StoredSymbol(kept, data.provider, data.currency)


def _check_bars(bar_days: dict[str, list[date]], provider: str) -> None:
    if empty := [symbol for symbol, days in bar_days.items() if not days]:
        if provider == IBKR:
            source = ""
            advice = f"Download them with `research.py download --symbols {','.join(empty)} --start YYYYMMDD`"
        else:
            source = f" from {provider}"
            advice = "Import them with `research.py ingest`"
        msg = f"no daily bars of {', '.join(empty)}{source}. {advice}"
        raise StrategyBacktestError(msg)


def _kept_aside(
    start: date, newest: date, markets: Collection[Market], first_unseen: Callable[[Sequence[date]], date]
) -> date:
    """The first day that a run from *start* must not reach."""
    try:
        day = first_unseen(all_days({market.name: sessions_of(market, start, newest) for market in markets}))
    except ValueError as exc:
        raise StrategyBacktestError(str(exc)) from exc
    if start >= day:
        msg = f"the days from {day} are kept aside for the check on unseen data. Choose an earlier start"
        raise StrategyBacktestError(msg)
    return day


def source_reader(implementations: Path) -> Callable[[StrategyRun], str]:
    """Reads the text of the file of a strategy. Line endings do not matter."""

    def read(run: StrategyRun) -> str:
        path = implementations / f"{run.file or run.name}.py"
        try:
            return path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            msg = f"unknown strategy {run.name}: there is no file {path}"
            raise StrategyBacktestError(msg) from exc

    return read


def _load_strategy(wanted: StrategyRun, source: str) -> TradedStrategy:
    try:
        strategy: BaseStrategy | BaseUniverseStrategy = build_strategy(
            load_strategy_source(source, f"{wanted.file or wanted.name}.py"), wanted.parameters
        )
    except ParameterError as exc:
        raise StrategyBacktestError(str(exc)) from exc
    if strategy.name != wanted.name:
        msg = f"the strategy in {wanted.file or wanted.name}.py calls itself {strategy.name}, not {wanted.name}"
        raise StrategyBacktestError(msg)
    if isinstance(strategy, BaseUniverseStrategy):
        if wanted.symbol or wanted.schedule != "daily":
            msg = f"{wanted.name} is a universe strategy and names its symbols and schedule itself"
            raise StrategyBacktestError(msg)
    elif not wanted.symbol:
        msg = f"{wanted.name} needs a symbol"
        raise StrategyBacktestError(msg)
    return TradedStrategy(strategy, wanted.weight, wanted.symbol, wanted.schedule)


def _form_of(item: TradedStrategy, source: str, config: SystemConfig, code_hash: str | None = None) -> TestedForm:
    """Everything that decides the trades of the strategy in this run."""
    kind: Literal["single", "universe"] = "universe" if isinstance(item.strategy, BaseUniverseStrategy) else "single"
    symbols = [*item.symbols, *item.extra_symbols]
    try:
        code_hash = code_hash or shared_code_hash(source)
    except ReleaseError as exc:
        raise StrategyBacktestError(str(exc)) from exc
    return TestedForm(
        strategy=item.name,
        kind=kind,
        source=source,
        parameters=item.strategy.parameters,
        symbols=item.symbols,
        extra_symbols=item.extra_symbols,
        schedule=item.frequency,
        settings=trade_settings(config, kind=kind, schedule=item.frequency, symbols=symbols),
        brackets=brackets_of(config, item.name) if kind == "universe" else None,
        code_hash=code_hash,
    )


def tested_form(run: StrategyRun, source: str, config: SystemConfig) -> TestedForm:
    """The form of one strategy, as a run with *config* would save it."""
    return _form_of(_load_strategy(run, source), source, config)


def load_symbols(symbols: Sequence[str], root: Path) -> dict[str, StoredSymbol]:
    """The daily bars of each symbol in the folder *root*, with their provider and currency from its metadata."""
    database = root / "metadata.sqlite"
    parquet = ParquetStore(root)
    metadata = MetadataIndex(database) if database.exists() else None
    try:
        loaded = {}
        for symbol in symbols:
            bars = parquet.read(symbol, _SEC_TYPE, _BAR_SIZE)
            entries = metadata.get_provenance(symbol, _SEC_TYPE, _BAR_SIZE) if metadata else []
            currencies = {currency for currency, _source, _label in entries} or {"USD"}
            if len(currencies) > 1:
                msg = f"{symbol} is stored with prices in {' and '.join(sorted(currencies))}"
                raise StrategyBacktestError(msg)
            imported = [label or "unknown" for _currency, source, label in entries if source != "ibkr"]
            provider = imported[0] if imported else "ibkr" if entries else "unknown"
            empty = pd.DataFrame(columns=["open", "high", "low", "close", "volume"], index=pd.DatetimeIndex([]))
            loaded[symbol] = StoredSymbol(empty if bars is None else bars, provider, currencies.pop())
        return loaded
    finally:
        if metadata:
            metadata.close()


def stored_rates(config: SystemConfig) -> ExchangeRates:
    return load_rates(ParquetStore(Path(config.storage.historical_data_path).resolve()), [("GBP", "USD")])


def _days(bars: pd.DataFrame) -> list[date]:
    return [stamp.date() for stamp in pd.DatetimeIndex(bars.index)]


def _warmed_up(
    strategies: Sequence[TradedStrategy],
    bar_days: dict[str, list[date]],
    sessions: dict[str, list[date]],
    warmup: int,
    day: date,
    config: SystemConfig,
) -> bool:
    """Whether every strategy has its warm-up in the bars of the last *warmup* sessions before *day*.

    The sessions are those of the market of each symbol.
    """
    for item in strategies:
        ready = []
        for symbol in [*item.symbols, *item.extra_symbols]:
            own = sessions[config.execution.market_of(symbol).name]
            index = bisect_left(own, day)
            oldest = own[max(index - warmup, 0)] if index else day
            ready.append(sum(oldest <= bar < day for bar in bar_days[symbol]) >= item.strategy.min_warmup_bars)
        universe = isinstance(item.strategy, BaseUniverseStrategy)
        needed_pct = config.execution.min_fresh_data_pct if universe else 100.0
        if 100.0 * sum(ready) / len(ready) < needed_pct:
            return False
    return True


# ── Holding and cash (R80) ───────────────────────────────────────────────


def _holding_rows(
    plan: RunPlan,
    tables: dict[str, list[dict[str, Any]]],
    metrics: str,
    rates: ExchangeRates,
    cash_rate_pct: float,
) -> dict[str, list[dict[str, Any]]]:
    """The value of holding by day, and the figures of holding and cash, for each strategy and the portfolio."""
    days = sorted({date.fromisoformat(row["day"]) for row in tables["backtest_equity"]})
    values: list[dict[str, Any]] = []
    figures: list[dict[str, Any]] = []
    for view, portfolio in json.loads(metrics).items():
        capital: dict[str, float] = {"": portfolio["start_equity"]}
        found: dict[str, list[float]] = {}
        parts = []
        for item, row in zip(plan.strategies, tables["backtest_strategies"], strict=True):
            capital[item.name] = json.loads(row["metrics"])[view]["start_equity"]
            found[item.name] = holding_curve(plan.symbols, item.symbols, days, capital[item.name], rates, view)
            parts.append((capital[item.name], found[item.name]))
        found[""] = portfolio_values(capital[""], parts)
        for name, held_values in found.items():
            values += [
                {"strategy": name, "day": day.isoformat(), "currency": view, "value": value}
                for day, value in zip(days, held_values, strict=True)
            ]
            cash = cash_growth(days, cash_rate_pct, capital[name], days[0] - timedelta(days=1))
            figures.append(
                {
                    "strategy": name,
                    "currency": view,
                    "holding": json.dumps(_figures([capital[name], *held_values], view), allow_nan=False),
                    "cash": json.dumps(_cash_figures([capital[name], *cash], view), allow_nan=False),
                }
            )
    return {"backtest_holding": values, "backtest_holding_figures": figures}


def holding_curve(
    symbols: Mapping[str, StoredSymbol],
    traded: Sequence[str],
    days: Sequence[date],
    capital: float,
    rates: ExchangeRates,
    view: str,
) -> list[float]:
    """The value at each close of holding the *traded* symbols in equal parts, in the currency *view* (R80)."""
    prices = {
        symbol: {
            stamp.date(): (float(opened), float(closed))
            for stamp, opened, closed in usable_bars(symbols[symbol].bars)[["open", "close"]].itertuples(name=None)
        }
        for symbol in traded
    }

    def rate(symbol: str, day: date) -> float:
        return float(rates.rate(symbols[symbol].currency, view, day).value)

    return holding_values(prices, days, capital, rate)


def _figures(curve: Sequence[float], view: str) -> dict[str, float | None]:
    """With the function of the strategy's own figures."""
    found = _metrics(curve, [], view)
    return {name: found[name] for name in _COMPARISON_FIGURES}


def _cash_figures(curve: Sequence[float], view: str) -> dict[str, float | None]:
    # Cash does not swing, so a Sharpe ratio of it would be a huge number that says nothing.
    return _figures(curve, view) | {"sharpe": None}


def period_figures(
    database: Path, run_id: str, currency: str, first: date, last: date, strategy: str = ""
) -> dict[str, dict[str, float | None]] | None:
    """The figures of ``strategy``, ``holding`` and ``cash`` over the days of a run from *first* to *last*.

    ``""`` is the portfolio. Each is measured from the value at the close before
    the first of these days. ``None`` for a run without the comparison. Raises
    ``ValueError`` if the run has none of these days.
    """
    store = BacktestStore(database)
    run = store.run(run_id)
    held = store.holding(run_id, currency).get(strategy)
    if run is None or not held:
        return None
    own = store.equity(run_id, currency)[strategy]
    days = [date.fromisoformat(row["day"]) for row in held]
    inside = [index for index, day in enumerate(days) if first <= day <= last]
    if not inside:
        msg = f"run {run_id} has no day from {first} to {last}"
        raise ValueError(msg)
    begin, end = inside[0], inside[-1] + 1
    if begin:
        start_own, start_held, since = own[begin - 1]["equity"], held[begin - 1]["value"], days[begin - 1]
    else:
        metrics = run.metrics if not strategy else _strategy_metrics(store, run_id, strategy)
        start_own = start_held = metrics[currency]["start_equity"]
        since = days[0] - timedelta(days=1)
    cash = cash_growth(days[begin:end], run.settings["backtest"]["cash_rate_pct"], start_own, since)
    return {
        "strategy": _figures([start_own, *(row["equity"] for row in own[begin:end])], currency),
        "holding": _figures([start_held, *(row["value"] for row in held[begin:end])], currency),
        "cash": _cash_figures([start_own, *cash], currency),
    }


def _strategy_metrics(store: BacktestStore, run_id: str, strategy: str) -> dict[str, Any]:
    return next(item["metrics"] for item in store.strategies(run_id) if item["strategy"] == strategy)


# ── Saving ───────────────────────────────────────────────────────────────


def result_rows(plan: RunPlan, result: StrategyBacktestResult) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """The rows of each result table without the run ID, and the metrics of the portfolio."""
    weights = {item.name: to_execution_decimal(item.weight) for item in plan.strategies}
    by_day: dict[tuple[date, str], list[StrategyDay]] = defaultdict(list)
    for entry in result.strategies:
        by_day[entry.day, entry.currency].append(entry)
    # What the account began with in each view, as the engine counted it
    initial = {
        day.currency: day.equity - sum((entry.profit for entry in by_day[day.day, day.currency]), _ZERO)
        for day in result.portfolio[: len(result.currencies)]
    }

    equity = [
        _equity_row(day.day, "", day.currency, day.equity, day.cost, day.exposure, by_day[day.day, day.currency])
        for day in result.portfolio
    ]
    equity += [
        _equity_row(
            entry.day,
            entry.strategy,
            entry.currency,
            weights[entry.strategy] * initial[entry.currency] + entry.profit,
            entry.cost,
            entry.exposure,
            [entry],
        )
        for entry in result.strategies
    ]

    def metrics(name: str) -> str:
        values = {}
        for view in result.currencies:
            curve = [initial[view] * (weights[name] if name else 1)] + [
                row["equity"] for row in equity if row["strategy"] == name and row["currency"] == view
            ]
            trades = [trade for trade in result.trades if not name or trade.strategy == name]
            values[view] = _metrics(curve, trades, view)
        return json.dumps(values, allow_nan=False, sort_keys=True)

    tables: dict[str, list[dict[str, Any]]] = {
        "backtest_strategies": [
            {
                "position": position,
                "strategy": item.name,
                "kind": form.kind,
                "source_hash": hashlib.sha256(form.source.encode()).hexdigest(),
                "parameters": json.dumps(item.strategy.parameters, allow_nan=False, sort_keys=True),
                "symbols": json.dumps(item.symbols),
                "extra_symbols": json.dumps(item.extra_symbols),
                "schedule": item.frequency,
                "weight": item.weight,
                "metrics": metrics(item.name),
                "form": form.to_json(),
                "fingerprint": form.fingerprint,
            }
            for position, (item, form) in enumerate(zip(plan.strategies, plan.forms, strict=True))
        ],
        "backtest_symbols": [_symbol_row(symbol, data) for symbol, data in plan.symbols.items()],
        "backtest_equity": equity,
        "backtest_trades": [_trade_row(number, trade) for number, trade in enumerate(result.trades, start=1)],
        "backtest_signals": [],
        "backtest_orders": [],
        "backtest_positions": [
            {
                "strategy": position.strategy,
                "symbol": position.symbol,
                "quantity": float(position.quantity),
                "entry_price": float(position.avg_entry_price),
            }
            for position in result.open_positions
        ],
        "backtest_findings": [
            {"symbol": finding.symbol, "day": finding.day.isoformat(), "kind": finding.kind, "text": finding.text}
            for finding in result.findings
        ],
    }
    for number, record in enumerate(result.signals, start=1):
        tables["backtest_signals"].append(
            {
                "number": number,
                "day": record.day.isoformat(),
                "strategy": record.strategy,
                "symbol": record.symbol,
                "signal": record.signal,
                "wanted": _float(record.wanted),
                "last_close": _float(record.last_close),
                "outcome": record.outcome,
                "reason": record.reason,
            }
        )
        for order_number, order in enumerate(record.orders, start=1):
            stop, target = order.brackets or (None, None)
            tables["backtest_orders"].append(
                {
                    "signal_number": number,
                    "number": order_number,
                    "action": order.action,
                    "order_type": order.order_type,
                    "good_for": order.good_for,
                    "quantity": float(order.quantity),
                    "limit_price": _float(order.limit_price),
                    "stop_price": _float(stop),
                    "target_price": _float(target),
                    "exit_reason": order.exit_reason,
                    "refused": order.refused,
                    "filled_quantity": float(order.filled_quantity),
                    "fill_price": _float(order.fill_price),
                    "entry_stop_price": _float(order.entry_stop),
                }
            )
    return tables, metrics("")


def _equity_row(
    day: date,
    strategy: str,
    currency: str,
    equity: Decimal,
    cost: Decimal,
    exposure: Decimal,
    parts: Iterable[StrategyDay],
) -> dict[str, Any]:
    parts = list(parts)
    return {
        "day": day.isoformat(),
        "strategy": strategy,
        "currency": currency,
        "equity": float(equity),
        "cost": float(cost),
        "exposure": float(exposure),
        "price_pnl": float(sum((part.realized.price + part.unrealized.price for part in parts), _ZERO)),
        "currency_pnl": float(sum((part.realized.currency + part.unrealized.currency for part in parts), _ZERO)),
        "commission": float(sum((part.commission for part in parts), _ZERO)),
    }


def _trade_row(number: int, trade: ClosedTrade) -> dict[str, Any]:
    row = {
        "number": number,
        "strategy": trade.strategy,
        "symbol": trade.symbol,
        "side": trade.side,
        "quantity": float(trade.quantity),
        "price_currency": trade.currency,
        "entry_day": trade.entry_day.isoformat(),
        "entry_price": float(trade.entry_price),
        "exit_day": trade.exit_day.isoformat(),
        "exit_price": float(trade.exit_price),
        "exit_reason": trade.exit_reason,
        "commission": float(trade.commission),
    }
    for view in VIEW_CURRENCIES:
        suffix = view.lower()
        row[f"price_pnl_{suffix}"] = float(trade.profits[view].price)
        row[f"currency_pnl_{suffix}"] = float(trade.profits[view].currency)
        row[f"commission_{suffix}"] = float(trade.commissions[view])
    return row


def _symbol_row(symbol: str, data: StoredSymbol) -> dict[str, Any]:
    days = _days(usable_bars(data.bars))
    return {
        "symbol": symbol,
        "provider": data.provider,
        "first_bar": _iso(days[0] if days else None),
        "last_bar": _iso(days[-1] if days else None),
        "data_hash": _data_hash(data),
    }


def _data_hash(data: StoredSymbol) -> str:
    return hashlib.sha256(data.bars.to_csv(lineterminator="\n").encode()).hexdigest()


def _metrics(curve: Sequence[Decimal | float], trades: Sequence[ClosedTrade], view: str) -> dict[str, float | None]:
    results = [float(trade.profits[view].total - trade.commissions[view]) for trade in trades]
    values = MetricsCalculator().compute_all(
        np.array([float(value) for value in curve], dtype=np.float64),
        trade_pnls=np.array(results, dtype=np.float64),
        bar_duration_minutes=RTH_MINUTES_PER_DAY,
    )
    return {name: value if math.isfinite(value) else None for name, value in values.items()}


def _insert(connection: sqlite3.Connection, table: str, rows: Sequence[dict[str, Any]]) -> None:
    """Add *rows*, which all have the same columns. Table and column names come from this module."""
    if rows:
        columns = list(rows[0])
        sql = f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({', '.join(f':{name}' for name in columns)})"  # noqa: S608
        connection.executemany(sql, rows)


def code_version_of_atlas() -> str | None:
    """The git commit of Atlas, with ``+changes`` if files differ from it. ``None`` without git."""
    git = shutil.which("git")
    if git is None:
        return None
    root = Path(__file__).resolve().parents[2]
    try:
        commit, changes = (
            subprocess.run(  # noqa: S603
                [git, *arguments], cwd=root, capture_output=True, text=True, check=True, timeout=10
            ).stdout.strip()
            for arguments in (("rev-parse", "HEAD"), ("status", "--porcelain"))
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return f"{commit}+changes" if changes else commit


def _float(value: Decimal | None) -> float | None:
    return None if value is None else float(value)


def _iso(day: date | None) -> str | None:
    return None if day is None else day.isoformat()
