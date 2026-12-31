"""History of what strategies wanted and what the account was worth, in ``audit.sqlite``.

It answers two questions later: why an order was not sent, and how equity
developed. Trading never depends on it, so a failed write only logs a warning.
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.core.currency import NO_PROFIT, VIEW_CURRENCIES, Profit, Valuation
from src.core.errors import StateError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping, Sequence
    from pathlib import Path

    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orders.execution import VirtualLedger
    from src.execution.orders.prices import PriceBook
    from src.execution.orders.rates import LiveRates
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
        entry_block TEXT,
        base_currency TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_strategy_signals_strategy ON strategy_signals (strategy_name, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_strategy_signals_rebalance ON strategy_signals (rebalance_id)",
    """
    CREATE TABLE IF NOT EXISTS portfolio_equity (
        session_date TEXT NOT NULL,
        currency TEXT NOT NULL,
        as_of TEXT NOT NULL,
        equity REAL NOT NULL,
        initial_equity REAL NOT NULL,
        price_pnl REAL NOT NULL,
        currency_pnl REAL NOT NULL,
        commission REAL NOT NULL,
        exposure REAL NOT NULL,
        broker_net_liquidation REAL,
        PRIMARY KEY (session_date, currency)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS strategy_equity (
        session_date TEXT NOT NULL,
        strategy_name TEXT NOT NULL,
        currency TEXT NOT NULL,
        as_of TEXT NOT NULL,
        realized_pnl REAL NOT NULL,
        unrealized_pnl REAL NOT NULL,
        price_pnl REAL NOT NULL,
        currency_pnl REAL NOT NULL,
        commission REAL NOT NULL,
        exposure REAL NOT NULL,
        market_value REAL NOT NULL,
        open_positions INTEGER NOT NULL,
        allocated REAL,
        PRIMARY KEY (session_date, strategy_name, currency)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS currency_exposure (
        session_date TEXT NOT NULL,
        strategy_name TEXT NOT NULL,
        currency TEXT NOT NULL,
        as_of TEXT NOT NULL,
        exposure_gbp REAL NOT NULL,
        exposure_usd REAL NOT NULL,
        cash REAL,
        PRIMARY KEY (session_date, strategy_name, currency)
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
that moment, in ``base_currency``. A backtest of the same days needs them
(``src/core/traded_past.py``).

The equity tables hold the newest values of each day in New York. ``as_of``
says when they were taken: Atlas may not have run until the close. There is one
row for each view currency, worked out as if it were the account's own: a total
in GBP times the rate of a day is not the total in USD. ``portfolio_equity.equity``
is ``initial_equity + price_pnl + currency_pnl - commission``, and the two parts
of the profit also add up to ``realized_pnl + unrealized_pnl``.

``currency_exposure`` holds the net value that depends on each currency, by what
a fund holds and not by what it is priced in. The rows of the whole account have
an empty ``strategy_name`` and the ``cash`` in that currency, which is negative
if IBKR lends it.
"""


@dataclass(frozen=True)
class TradingTerms:
    """What a strategy could work with at the moment of a signal, in ``base_currency``."""

    capital: Decimal
    """Its share of the equity."""
    account_equity: Decimal | None
    entry_block: str | None
    """Why it could not open or enlarge a position, if so."""
    base_currency: str


@dataclass(frozen=True)
class StrategyEquity:
    """Result and exposure of one strategy since it started, in one view currency."""

    strategy_name: str
    valuation: Valuation
    commission: Decimal
    allocated: Decimal | None


@dataclass(frozen=True)
class PortfolioEquity:
    """The account as Atlas counts it, in one view currency."""

    currency: str
    initial_equity: Decimal
    broker_net_liquidation: Decimal | None
    strategies: Sequence[StrategyEquity]

    @property
    def profit(self) -> Profit:
        """Realised and unrealised, before commissions."""
        return sum((row.valuation.realized + row.valuation.unrealized for row in self.strategies), NO_PROFIT)

    @property
    def commission(self) -> Decimal:
        """All commissions paid."""
        return sum((row.commission for row in self.strategies), _ZERO)

    @property
    def equity(self) -> Decimal:
        """The starting equity with everything won and lost since."""
        return self.initial_equity + self.profit.total - self.commission


@dataclass(frozen=True)
class CurrencyExposure:
    """The net value of a strategy, or of the account if it has no name, that depends on one currency."""

    strategy_name: str
    currency: str
    in_views: Mapping[str, Decimal]
    cash: Decimal | None = None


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
            terms.base_currency if terms is not None else None,
        )
        self._write(
            f"signal of {strategy_name}",
            [
                (
                    "INSERT INTO strategy_signals (recorded_at, bar_time, strategy_name, strategy_type, symbol, "
                    "signal, target_quantity, confidence, limit_price, stop_price, target_price, last_price, "
                    "outcome, reason, order_id, rebalance_id, release_id, capital, account_equity, entry_block, "
                    "base_currency) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    row,
                )
            ],
        )

    def largest_target(self, strategy_name: str, signals: int) -> float | None:
        """The most shares of one symbol that its newest *signals* asked for, or ``None`` if none did."""
        if self._path is None:
            return None
        with closing(sqlite3.connect(str(self._path), timeout=_BUSY_TIMEOUT_SECONDS)) as conn:
            [(largest,)] = conn.execute(
                "SELECT MAX(ABS(target_quantity)) FROM (SELECT target_quantity FROM strategy_signals "
                "WHERE strategy_name = ? AND target_quantity != 0 ORDER BY id DESC LIMIT ?)",
                (strategy_name, signals),
            ).fetchall()
        return None if largest is None else float(largest)

    def _terms(self, strategy_name: str) -> TradingTerms | None:
        if self._terms_of is None:
            return None
        try:
            return self._terms_of(strategy_name)
        except (sqlite3.Error, StateError, KeyError) as exc:  # a strategy without a weight, or no database
            logger.warning("Could not read the capital of '%s' for the records: %s", strategy_name, exc, extra=_DOMAIN)
            return None

    def record_equity(
        self, day: date, views: Iterable[PortfolioEquity], exposures: Iterable[CurrencyExposure] = ()
    ) -> None:
        """Replace the equity and the currency exposure of *day* by these newer values."""
        as_of = datetime.now(UTC).isoformat()
        statements: list[tuple[str, tuple[object, ...]]] = []
        for view in views:
            statements.append(
                (
                    "INSERT OR REPLACE INTO portfolio_equity "
                    "(session_date, currency, as_of, equity, initial_equity, price_pnl, currency_pnl, commission, "
                    "exposure, broker_net_liquidation) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        day.isoformat(),
                        view.currency,
                        as_of,
                        float(view.equity),
                        float(view.initial_equity),
                        float(view.profit.price),
                        float(view.profit.currency),
                        float(view.commission),
                        float(sum(row.valuation.exposure for row in view.strategies)),
                        float(view.broker_net_liquidation) if view.broker_net_liquidation is not None else None,
                    ),
                )
            )
            statements += [
                (
                    "INSERT OR REPLACE INTO strategy_equity "
                    "(session_date, strategy_name, currency, as_of, realized_pnl, unrealized_pnl, price_pnl, "
                    "currency_pnl, commission, exposure, market_value, open_positions, allocated) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        day.isoformat(),
                        row.strategy_name,
                        view.currency,
                        as_of,
                        float(row.valuation.realized.total),
                        float(row.valuation.unrealized.total),
                        float(row.valuation.realized.price + row.valuation.unrealized.price),
                        float(row.valuation.realized.currency + row.valuation.unrealized.currency),
                        float(row.commission),
                        float(row.valuation.exposure),
                        float(row.valuation.market_value),
                        row.valuation.open_positions,
                        float(row.allocated) if row.allocated is not None else None,
                    ),
                )
                for row in view.strategies
            ]
        statements.append(("DELETE FROM currency_exposure WHERE session_date = ?", (day.isoformat(),)))
        statements += [
            (
                "INSERT INTO currency_exposure "
                "(session_date, strategy_name, currency, as_of, exposure_gbp, exposure_usd, cash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    day.isoformat(),
                    row.strategy_name,
                    row.currency,
                    as_of,
                    float(row.in_views["GBP"]),
                    float(row.in_views["USD"]),
                    float(row.cash) if row.cash is not None else None,
                ),
            )
            for row in exposures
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
    """Keeps today's rows of the equity tables up to date while Atlas runs."""

    def __init__(  # noqa: PLR0913 — one source for each fact
        self,
        *,
        history: HistoryStore,
        equity_provider: DrawdownMonitor,
        ledger: VirtualLedger,
        allocator: CapitalAllocator,
        initial_equity: Mapping[str, Decimal],
        commissions: Callable[[str], Mapping[str, Decimal]],
        prices: PriceBook,
        rates: LiveRates,
        exposure_currency: Callable[[str], str],
    ) -> None:
        self._history = history
        self._equity_provider = equity_provider
        self._ledger = ledger
        self._allocator = allocator
        self._initial_equity = initial_equity
        self._commissions = commissions
        self._prices = prices
        self._rates = rates
        self._exposure_currency = exposure_currency
        self._reported_on: date | None = None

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
        await self._equity_provider.get_equity()  # values every position
        try:
            views = [self._view(currency) for currency in VIEW_CURRENCIES]
        except sqlite3.Error as exc:
            logger.warning("Could not read the commissions, so equity is not saved: %s", exc, extra=_DOMAIN)
            return
        exposures = self._exposures()
        self._history.record_equity(day, views, exposures)
        if day != self._reported_on and self._report(
            next(view for view in views if view.currency == self._rates.base), exposures
        ):
            self._reported_on = day

    def _view(self, currency: str) -> PortfolioEquity:
        broker = self._prices.broker_net_liquidation
        rows = self._strategies(currency)
        view = PortfolioEquity(
            currency=currency,
            initial_equity=self._initial_equity[currency],
            broker_net_liquidation=(
                broker * self._rates.rate(self._prices.account_currency, currency)
                if broker is not None and self._prices.account_currency is not None
                else None
            ),
            strategies=rows,
        )
        shares = self._allocator.get_all_summaries()
        return replace(
            view,
            strategies=[
                replace(row, allocated=shares[row.strategy_name].weight * view.equity)
                if row.strategy_name in shares
                else row
                for row in rows
            ],
        )

    def _strategies(self, currency: str) -> list[StrategyEquity]:
        commissions = self._commissions(currency)
        held = self._ledger.valuations(currency)
        return [
            StrategyEquity(name, held.get(name, Valuation()), commissions.get(name, _ZERO), None)
            for name in sorted({*held, *self._allocator.get_all_summaries(), *commissions})
        ]

    def _exposures(self) -> list[CurrencyExposure]:
        """What depends on each currency: of the account with its cash, then of each strategy."""
        cash = dict(self._prices.cash)
        values: dict[tuple[str, str], dict[str, Decimal]] = {
            ("", currency): dict.fromkeys(VIEW_CURRENCIES, _ZERO) for currency in cash
        }
        for view in VIEW_CURRENCIES:
            for (strategy, symbol), value in self._ledger.values(view).items():
                currency = self._exposure_currency(symbol)
                for owner in ("", strategy):
                    values.setdefault((owner, currency), dict.fromkeys(VIEW_CURRENCIES, _ZERO))[view] += value
        return [
            CurrencyExposure(owner, currency, in_views, cash.get(currency) if not owner else None)
            for (owner, currency), in_views in sorted(values.items())
        ]

    def _report(self, view: PortfolioEquity, exposures: Iterable[CurrencyExposure]) -> bool:
        """Say in the log what a move of each foreign currency would cost or bring. ``False`` if there is none."""
        found = False
        for row in exposures:
            value = row.in_views[view.currency]
            if row.strategy_name or row.currency == view.currency or not value:
                continue
            found = True
            logger.info(
                "Currency risk: %.0f %s, %.1f%% of equity, depends on %s. If %s moves by 1%% that is %.0f %s, by 5%% "
                "%.0f %s. Cash of %.0f %s is not counted.",
                value,
                view.currency,
                100 * value / view.equity if view.equity else _ZERO,
                row.currency,
                row.currency,
                abs(value) / 100,
                view.currency,
                abs(value) / 20,
                view.currency,
                row.cash or _ZERO,
                row.currency,
                extra=_DOMAIN,
            )
        return found
