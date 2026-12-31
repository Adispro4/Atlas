"""The daily equity of an account and of its strategies, and what follows from it (R48, R49, R68).

Read-only, from ``portfolio_equity``, ``strategy_equity`` and ``session_state``. Atlas
stores both views of each day, so the rows of one currency are read and nothing is
converted. As in ``store.py``, a file or table that is not there gives nothing, and
one that cannot be read gives a sentence.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.core import performance
from src.dashboard.store import table_columns, table_rows


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from pathlib import Path

    from src.dashboard.settings import Account


__all__: list[str] = [
    "EquityBook",
    "EquityDay",
    "Measures",
    "Series",
    "SessionFacts",
    "measures",
    "read_equity",
    "read_session",
    "today",
]

_NEW_YORK = ZoneInfo("America/New_York")
"""``session_date`` is the day there."""
_UNREADABLE = (sqlite3.Error, OSError, ValueError, TypeError, ArithmeticError)


def today() -> date:
    return datetime.now(UTC).astimezone(_NEW_YORK).date()


@dataclass(frozen=True)
class EquityDay:
    """One row of an equity table. Profits are since the start and after commissions."""

    day: date
    profit: Decimal
    capital: Decimal | None
    """The equity of the account, or what was allocated to the strategy."""
    exposure: Decimal
    open_profit: Decimal | None = None
    open_positions: int | None = None


@dataclass(frozen=True)
class Series:
    """The rows of the account or of one strategy, oldest first."""

    rows: tuple[EquityDay, ...]
    first_capital: Decimal | None
    """What the return of the first row is measured against."""

    @property
    def newest(self) -> EquityDay:
        return self.rows[-1]

    @property
    def days(self) -> list[date]:
        return [row.day for row in self.rows]

    def day_profits(self) -> list[Decimal]:
        return performance.daily_profits([row.profit for row in self.rows])

    def returns(self) -> list[float | None]:
        return performance.daily_returns(self.day_profits(), [row.capital for row in self.rows], self.first_capital)


@dataclass(frozen=True)
class EquityBook:
    """What the databases know about the money of an account in one currency."""

    currency: str
    portfolio: Series | None = None
    strategies: Mapping[str, Series] = field(default_factory=dict)
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Measures:
    """The figures of a series, as of its newest row. Shares are parts of 1."""

    day: date
    profit_day: Decimal
    return_day: float | None
    profit_total: Decimal
    return_total: float | None
    drawdown: float | None
    """Below the highest value so far: 0 or less."""
    sharpe_recent: float | None
    sharpe_all: float | None
    missing_weekdays: int


@dataclass(frozen=True)
class SessionFacts:
    """What ``live.py`` acts on: the figures of its daily loss limit and of its kill switch."""

    base_currency: str | None
    session_day: date | None
    start_equity: Decimal | None
    halt_day: date | None
    high_water_mark: Decimal | None
    problem: str | None = None


def measures(series: Series) -> Measures:
    """The figures of *series*, which must have at least one row."""
    returns = series.returns()
    curve = performance.strung_curve(returns)
    falls = performance.falls_of(curve)
    value = curve[-1]
    return Measures(
        day=series.newest.day,
        profit_day=series.day_profits()[-1],
        return_day=returns[-1],
        profit_total=series.newest.profit,
        return_total=None if value is None else value - 1,
        drawdown=falls[-1],
        sharpe_recent=performance.running_sharpe(returns, performance.SHARPE_DAYS),
        sharpe_all=performance.running_sharpe(returns),
        missing_weekdays=performance.weekdays_without_row(series.days),
    )


def read_equity(account: Account, currency: str) -> EquityBook:
    """Every stored day of the account and of its strategies, in *currency*."""
    path = account.audit_db
    problems: list[str] = []
    portfolio: Series | None = None
    strategies: dict[str, Series] = {}
    try:
        portfolio = _portfolio(path, currency)
    except _UNREADABLE as exc:
        problems.append(_problem(path, exc))
    try:
        strategies = _strategies(path, currency)
    except _UNREADABLE as exc:
        problems.append(_problem(path, exc))
    return EquityBook(currency, portfolio, strategies, tuple(dict.fromkeys(problems)))


def read_session(account: Account) -> SessionFacts:
    """What ``session_state`` holds. A column that is not there yet gives ``None``."""
    path = account.state_db
    wanted = (
        "base_currency",
        "daily_session_date",
        "daily_session_start_equity",
        "daily_halt_date",
        "high_water_mark_equity",
    )
    try:
        known = table_columns(path, "session_state")
        chosen = ", ".join(name if name in known else "NULL" for name in wanted)
        found = table_rows(path, "session_state", f"SELECT {chosen} FROM session_state WHERE id = 1")  # noqa: S608 - fixed names
        if not found:
            return SessionFacts(None, None, None, None, None)
        base, session, start, halt, mark = found[0]
        return SessionFacts(
            None if base is None else str(base),
            _day(session),
            _money(start),
            _day(halt),
            _money(mark),
        )
    except _UNREADABLE as exc:
        return SessionFacts(None, None, None, None, None, _problem(path, exc))


def _portfolio(path: Path, currency: str) -> Series | None:
    columns = table_columns(path, "portfolio_equity")
    if not columns:
        return None
    # A database from before both currencies were stored holds dollars, and its equity says the profit.
    old = "currency" not in columns
    if old and currency != "USD":
        return None
    profit = "equity - initial_equity" if "price_pnl" not in columns else "price_pnl, currency_pnl, commission"
    where = "" if old else "WHERE currency = ?"
    found = table_rows(
        path,
        "portfolio_equity",
        f"SELECT session_date, equity, initial_equity, exposure, {profit} FROM portfolio_equity {where} "  # noqa: S608
        "ORDER BY session_date",
        () if old else (currency,),
    )
    rows = tuple(
        EquityDay(date.fromisoformat(str(day)), _profit(parts), _amount(equity), _amount(exposure))
        for day, equity, _initial, exposure, *parts in found
    )
    return Series(rows, _amount(found[0][2])) if rows else None


def _strategies(path: Path, currency: str) -> dict[str, Series]:
    columns = table_columns(path, "strategy_equity")
    if not columns:
        return {}
    old = "currency" not in columns
    if old and currency != "USD":
        return {}
    parts = "price_pnl, currency_pnl" if "price_pnl" in columns else "realized_pnl, unrealized_pnl"
    where = "" if old else "WHERE currency = ?"
    found = table_rows(
        path,
        "strategy_equity",
        "SELECT strategy_name, session_date, allocated, exposure, unrealized_pnl, open_positions, "  # noqa: S608
        f"{parts}, commission FROM strategy_equity {where} ORDER BY strategy_name, session_date",
        () if old else (currency,),
    )
    rows: dict[str, list[EquityDay]] = {}
    for name, day, allocated, exposure, open_profit, positions, *amounts in found:
        rows.setdefault(str(name), []).append(
            EquityDay(
                date.fromisoformat(str(day)),
                _profit(amounts),
                None if allocated is None else _amount(allocated),
                _amount(exposure),
                _amount(open_profit),
                int(str(positions)),
            )
        )
    return {name: Series(tuple(days), days[0].capital) for name, days in rows.items()}


def _profit(parts: Sequence[object]) -> Decimal:
    """One amount as it is, or price and currency profit less the commission."""
    if len(parts) == 1:
        return _amount(parts[0])
    price, rate, commission = parts
    return _amount(price) + _amount(rate) - _amount(commission)


def _amount(value: object) -> Decimal:
    number = float(str(value))
    if not math.isfinite(number):
        msg = f"amount that is not a number: {value}"
        raise ValueError(msg)
    return Decimal(str(number))


def _money(value: object) -> Decimal | None:
    return None if value is None or value == "" else _amount(value)


def _day(value: object) -> date | None:
    return None if value is None else date.fromisoformat(str(value))


def _problem(path: Path, exc: Exception) -> str:
    return f"{path.name} cannot be read: {exc}"
