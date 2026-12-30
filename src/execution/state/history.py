"""History of what strategies wanted and what the account was worth, in ``audit.sqlite``.

It answers two questions later: why an order was not sent, and how equity
developed. Trading never depends on it, so a failed write only logs a warning.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.core.errors import StateError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from pathlib import Path

    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orders.execution import VirtualLedger
    from src.execution.orders.risk import DrawdownMonitor
    from src.strategy.models import SignalOutput

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[ORDER.MGMT]"}

_NEW_YORK = ZoneInfo("America/New_York")
_SATURDAY = 5
_ZERO = Decimal(0)
_BUSY_TIMEOUT_SECONDS = 1.0
"""A write runs on the event loop, so it must not wait long for a locked file."""

EQUITY_INTERVAL_SECONDS = 60.0

HISTORY_DDLS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS strategy_signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        recorded_at TEXT NOT NULL,
        bar_time TEXT,
        strategy_name TEXT NOT NULL,
        strategy_type TEXT NOT NULL,
        symbol TEXT,
        signal INTEGER,
        target_quantity REAL,
        confidence REAL,
        limit_price REAL,
        stop_price REAL,
        target_price REAL,
        last_price REAL,
        outcome TEXT NOT NULL,
        reason TEXT,
        order_id INTEGER,
        rebalance_id TEXT,
        release_id TEXT,
        capital REAL,
        account_equity REAL,
        entry_block TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_strategy_signals_strategy ON strategy_signals (strategy_name, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_strategy_signals_rebalance ON strategy_signals (rebalance_id)",
    """
    CREATE TABLE IF NOT EXISTS portfolio_equity (
        session_date TEXT PRIMARY KEY,
        as_of TEXT NOT NULL,
        equity REAL NOT NULL,
        initial_equity REAL NOT NULL,
        exposure REAL NOT NULL,
        broker_net_liquidation REAL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS strategy_equity (
        session_date TEXT NOT NULL,
        strategy_name TEXT NOT NULL,
        as_of TEXT NOT NULL,
        realized_pnl REAL NOT NULL,
        unrealized_pnl REAL NOT NULL,
        commission REAL NOT NULL,
        exposure REAL NOT NULL,
        market_value REAL NOT NULL,
        open_positions INTEGER NOT NULL,
        allocated REAL,
        PRIMARY KEY (session_date, strategy_name)
    )
    """,
)
"""``strategy_signals`` joins ``order_audit`` on ``rebalance_id``.

``outcome`` is the status of the ``OrderResult`` if the signal reached the
execution manager, else one of:

- ``no_signal``: the strategy ran and wanted no change.
- ``skipped``: the strategy or its signal was held back, for the given reason.
- ``failed``: the strategy raised an error, took too long, or returned something invalid.
- ``missed``: the run did not take place.
- ``waiting``: a buy that waits for the sells of its rebalance. A second row follows.
- ``queued``: handed to the signal ranker, which decides.

``capital``, ``account_equity`` and ``entry_block`` are the ``TradingTerms`` of
that moment. A backtest of the same days needs them (``src/core/traded_past.py``).

The equity tables hold the newest values of each day in New York. ``as_of``
says when they were taken: Atlas may not have run until the close. Amounts are
in USD. ``portfolio_equity.equity`` is ``initial_equity`` plus, over all
strategies, ``realized_pnl + unrealized_pnl - commission``.
"""


@dataclass(frozen=True)
class TradingTerms:
    """What a strategy could work with at the moment of a signal, in USD."""

    capital: Decimal
    """Its share of the equity."""
    account_equity: Decimal | None
    entry_block: str | None
    """Why it could not open or enlarge a position, if so."""


@dataclass(frozen=True)
class StrategyEquity:
    """Profit, loss and exposure of one strategy since it started."""

    strategy_name: str
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    commission: Decimal
    exposure: Decimal
    market_value: Decimal
    open_positions: int
    allocated: Decimal | None


class HistoryStore:
    """Writes the history tables. Without a path it does nothing."""

    def __init__(
        self,
        audit_db_path: Path | None,
        release_ids: Mapping[str, str] | None = None,
        terms_of: Callable[[str], TradingTerms] | None = None,
    ) -> None:
        self._path = audit_db_path
        self._release_ids = release_ids or {}
        self._terms_of = terms_of

    def record_signal(  # noqa: PLR0913 — one argument for each fact about a signal
        self,
        strategy_name: str,
        outcome: str,
        *,
        reason: str | None = None,
        strategy_type: str = "single_symbol",
        symbol: str | None = None,
        signal: SignalOutput | None = None,
        target_quantity: float | None = None,
        last_price: float | None = None,
        bar_time: datetime | None = None,
        order_id: int | None = None,
        rebalance_id: str | None = None,
    ) -> None:
        """Record what a strategy wanted for one symbol, and what became of it.

        *target_quantity* is the signed position it wanted. It is needed only without a *signal*.
        """
        metadata = signal.metadata if signal is not None else None
        terms = self._terms(strategy_name)
        equity = terms.account_equity if terms is not None else None
        if signal is not None and signal.signal != 0:
            target_quantity = signal.signal * signal.target_position_size
        row = (
            datetime.now(UTC).isoformat(),
            bar_time.isoformat() if bar_time is not None else None,
            strategy_name,
            strategy_type,
            symbol,
            signal.signal if signal is not None else None,
            target_quantity,
            signal.confidence if signal is not None else None,
            metadata.limit_price if metadata is not None else None,
            (metadata.stop_loss_price or None) if metadata is not None else None,
            (metadata.take_profit_price or None) if metadata is not None else None,
            last_price,
            outcome,
            reason,
            order_id,
            rebalance_id,
            self._release_ids.get(strategy_name),
            float(terms.capital) if terms is not None and equity is not None else None,
            float(equity) if equity is not None else None,
            terms.entry_block if terms is not None else None,
        )
        self._write(
            f"signal of {strategy_name}",
            [
                (
                    "INSERT INTO strategy_signals (recorded_at, bar_time, strategy_name, strategy_type, symbol, "
                    "signal, target_quantity, confidence, limit_price, stop_price, target_price, last_price, "
                    "outcome, reason, order_id, rebalance_id, release_id, capital, account_equity, entry_block) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
            ],
        )

    def _terms(self, strategy_name: str) -> TradingTerms | None:
        if self._terms_of is None:
            return None
        try:
            return self._terms_of(strategy_name)
        except (sqlite3.Error, StateError, KeyError) as exc:  # a strategy without a weight, or no database
            logger.warning("Could not read the capital of '%s' for the records: %s", strategy_name, exc, extra=_DOMAIN)
            return None

    def record_equity(
        self,
        day: date,
        *,
        equity: Decimal,
        initial_equity: Decimal,
        broker_net_liquidation: Decimal | None,
        strategies: Iterable[StrategyEquity],
    ) -> None:
        """Replace the equity of *day* by these newer values."""
        as_of = datetime.now(UTC).isoformat()
        rows = list(strategies)
        broker = float(broker_net_liquidation) if broker_net_liquidation is not None else None
        exposure = float(sum(row.exposure for row in rows))
        statements: list[tuple[str, tuple[object, ...]]] = [
            (
                "INSERT OR REPLACE INTO portfolio_equity "
                "(session_date, as_of, equity, initial_equity, exposure, broker_net_liquidation) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (day.isoformat(), as_of, float(equity), float(initial_equity), exposure, broker),
            )
        ]
        statements += [
            (
                "INSERT OR REPLACE INTO strategy_equity "
                "(session_date, strategy_name, as_of, realized_pnl, unrealized_pnl, commission, exposure, "
                "market_value, open_positions, allocated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    day.isoformat(),
                    row.strategy_name,
                    as_of,
                    float(row.realized_pnl),
                    float(row.unrealized_pnl),
                    float(row.commission),
                    float(row.exposure),
                    float(row.market_value),
                    row.open_positions,
                    float(row.allocated) if row.allocated is not None else None,
                ),
            )
            for row in rows
        ]
        self._write(f"equity of {day}", statements)

    def _write(self, what: str, statements: list[tuple[str, tuple[object, ...]]]) -> None:
        if self._path is None:
            return
        try:
            with closing(sqlite3.connect(str(self._path), timeout=_BUSY_TIMEOUT_SECONDS)) as conn, conn:
                for sql, values in statements:
                    conn.execute(sql, values)
        except (sqlite3.Error, OSError) as exc:
            logger.warning("Could not save the %s: %s", what, exc, extra=_DOMAIN)


def report_failure(task: asyncio.Task[None]) -> None:
    """Done callback for a recording task: says so in the log if it broke."""
    if not task.cancelled() and (exc := task.exception()) is not None:
        logger.error("Equity is no longer recorded. Trading is not affected.", exc_info=exc, extra=_DOMAIN)


class EquityRecorder:
    """Keeps today's row of the equity tables up to date while Atlas runs."""

    def __init__(
        self,
        *,
        history: HistoryStore,
        equity_provider: DrawdownMonitor,
        ledger: VirtualLedger,
        allocator: CapitalAllocator,
        initial_equity: Decimal,
        commissions: Callable[[], Mapping[str, Decimal]],
        broker_net_liquidation: Callable[[], Decimal | None],
    ) -> None:
        self._history = history
        self._equity_provider = equity_provider
        self._ledger = ledger
        self._allocator = allocator
        self._initial_equity = initial_equity
        self._commissions = commissions
        self._broker_net_liquidation = broker_net_liquidation

    async def run(self, equity_known: asyncio.Event) -> None:
        """Record equity once a minute, from the moment that every position has a price."""
        await equity_known.wait()
        while True:
            await self.record()
            await asyncio.sleep(EQUITY_INTERVAL_SECONDS)

    async def record(self) -> None:
        """Record the equity of this moment. Weekends are left out."""
        day = datetime.now(UTC).astimezone(_NEW_YORK).date()
        if day.weekday() >= _SATURDAY:
            return
        try:
            equity = await self._equity_provider.get_equity()  # also values every position
            strategies = self._strategies(equity)
        except sqlite3.Error as exc:
            logger.warning("Could not read the commissions, so equity is not saved: %s", exc, extra=_DOMAIN)
            return
        self._history.record_equity(
            day,
            equity=equity,
            initial_equity=self._initial_equity,
            broker_net_liquidation=self._broker_net_liquidation(),
            strategies=strategies,
        )

    def _strategies(self, equity: Decimal) -> list[StrategyEquity]:
        commissions = self._commissions()
        capital = self._allocator.get_all_summaries()
        held = self._ledger.get_all_positions()
        rows = []
        for name in sorted({*held, *capital, *commissions}):
            positions = list(held.get(name, {}).values())
            values = [p.quantity * p.avg_entry_price + p.unrealized_pnl for p in positions if p.quantity]
            rows.append(
                StrategyEquity(
                    strategy_name=name,
                    realized_pnl=sum((p.realized_pnl for p in positions), _ZERO),
                    unrealized_pnl=sum((p.unrealized_pnl for p in positions if p.quantity), _ZERO),
                    commission=commissions.get(name, _ZERO),
                    exposure=sum((abs(value) for value in values), _ZERO),
                    market_value=sum(values, _ZERO),
                    open_positions=len(values),
                    allocated=capital[name].weight * equity if name in capital else None,
                )
            )
        return rows
