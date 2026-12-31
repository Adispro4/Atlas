"""What the Risk and capital page and the Currency page both need: positions, exchange rate and cash.

It only reads. ``None`` always stands for "not known", never for zero.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from src.core.const import ORPHAN_STRATEGY_NAME
from src.core.errors import ConfigurationError
from src.dashboard.backtest_shared import day_words
from src.dashboard.formatting import age_in_words
from src.dashboard.settings import check_account
from src.dashboard.store import read_holdings, table_columns, table_rows


if TYPE_CHECKING:
    from src.core.config import SystemConfig
    from src.dashboard.settings import Account
    from src.dashboard.trading_process import ProcessView


__all__: list[str] = [
    "CURRENCY_WORDS",
    "NOT_KNOWN",
    "UNREADABLE",
    "Cash",
    "Held",
    "Positions",
    "Rate",
    "bar",
    "config_of",
    "number_of",
    "problem",
    "read_cash",
    "read_cash_by_day",
    "read_positions",
    "read_rate",
    "strategy_title",
]

NOT_KNOWN = "Not known"
UNREADABLE = (sqlite3.Error, OSError, ValueError, TypeError, ArithmeticError)
CURRENCY_WORDS = {"GBP": "pounds", "USD": "dollars"}
_PAIR = ("GBP", "USD")


@dataclass(frozen=True)
class Held:
    """A position of one strategy. The price and value are in *currency*, in which it is paid."""

    strategy: str
    symbol: str
    quantity: Decimal
    """Negative for a short position."""
    price: Decimal
    currency: str
    newest_price: bool
    """``False`` if no newer price is known and *price* is what was paid."""

    @property
    def value(self) -> Decimal:
        return self.quantity * self.price


@dataclass(frozen=True)
class Positions:
    """``held`` is ``None`` if the positions cannot be known."""

    held: tuple[Held, ...] | None
    note: str
    """When they are of."""
    problems: tuple[str, ...] = ()

    @property
    def priced_at_cost(self) -> list[str]:
        """Symbols for which the price paid stands in for the newest one."""
        return sorted({position.symbol for position in self.held or () if not position.newest_price})


@dataclass(frozen=True)
class Rate:
    """Dollars for one pound, and when that was. Both ``None`` if no rate is known."""

    dollars: Decimal | None = None
    as_of: datetime | None = None
    problem: str | None = None

    def convert(self, amount: Decimal | None, currency: str, into: str) -> Decimal | None:
        if amount is None:
            return None
        if currency == into:
            return amount
        if self.dollars is None or {currency, into} != set(_PAIR):
            return None
        return amount * self.dollars if currency == _PAIR[0] else amount / self.dollars


@dataclass(frozen=True)
class Cash:
    """Cash at IBKR by currency. ``amounts`` is ``None`` if none is known. Negative is a loan."""

    amounts: dict[str, Decimal] | None
    note: str
    live: bool = False
    problems: tuple[str, ...] = field(default=())

    def of(self, currency: str) -> Decimal | None:
        """IBKR lists only the currencies that the account has, so one that is missing is zero."""
        if self.amounts is None:
            return None
        return self.amounts.get(currency, Decimal(0))


def problem(account_file: str, exc: Exception) -> str:
    return f"{account_file} cannot be read: {exc}"


def strategy_title(name: str) -> str:
    return "Belongs to no strategy" if name == ORPHAN_STRATEGY_NAME else name


def number_of(text: object) -> Decimal | None:
    """A finite number, or ``None``."""
    if text is None:
        return None
    try:
        value = Decimal(str(text))
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def bar(amount: Decimal | None, whole: Decimal | None) -> float | None:
    """The width of a bar in percent, or ``None`` if there is nothing to draw it from."""
    if amount is None or whole is None or whole <= 0:
        return None
    share = float(amount / whole) * 100
    return round(min(max(share, 0.0), 100.0), 2) if math.isfinite(share) else None


def config_of(account: Account) -> tuple[SystemConfig | None, str | None]:
    """The config as ``live.py`` would read it now, or why it cannot be read."""
    try:
        return check_account(account.config_path), None
    except ConfigurationError as exc:
        return None, f"The settings of this account cannot be read. {exc}"


def read_positions(account: Account, view: ProcessView) -> Positions:
    """From the trading process while it answers, else as the state database last recorded them."""
    live = view.live
    if live is not None:
        found = []
        unclear = []
        for status in live.strategies:
            for held in status.positions:
                quantity = number_of(held.quantity)
                newest = number_of(held.last_price)
                paid = number_of(held.avg_entry_price)
                price = newest if newest is not None and newest > 0 else paid
                if quantity is None or price is None:
                    unclear.append(f"Atlas gave no usable figures for {held.symbol}.")
                    continue
                if quantity:
                    found.append(Held(status.name, held.symbol, quantity, price, held.currency, price is newest))
        note = "As Atlas has them now."
        return Positions(None if unclear else tuple(found), note, tuple(unclear))

    path = account.state_db
    try:
        recorded = bool(table_columns(path, "strategy_positions"))
    except UNREADABLE as exc:
        return Positions(None, "", (problem(path.name, exc),))
    if not recorded:
        return Positions(None, "No positions are recorded yet.")
    holdings = read_holdings(account)
    failed = tuple(text for text in holdings.problems if text.startswith(path.name))
    if failed:
        return Positions(None, "", failed)
    seen = "" if holdings.heartbeat is None else f", {age_in_words(holdings.heartbeat)}"
    return Positions(
        tuple(
            Held(
                p.strategy_name, p.symbol, Decimal(str(p.quantity)), Decimal(str(p.avg_entry_price)), p.currency, False
            )
            for p in holdings.positions
        ),
        f"As Atlas last recorded them{seen}.",
    )


def read_rate(account: Account) -> Rate:
    """The newest rate that the trading process saved."""
    path = account.state_db
    try:
        found = table_rows(path, "exchange_rates", "SELECT rate, as_of FROM exchange_rates WHERE pair = 'GBP.USD'")
        if not found:
            return Rate()
        value, moment = found[0]
        dollars = number_of(value)
        as_of = datetime.fromisoformat(str(moment))
        if dollars is None or dollars <= 0 or as_of.tzinfo is None:
            msg = f"not an exchange rate: {value} of {moment}"
            raise ValueError(msg)
    except UNREADABLE as exc:
        return Rate(problem=problem(path.name, exc))
    return Rate(dollars, as_of)


def read_cash_by_day(account: Account) -> dict[date, dict[str, Decimal]]:
    """The recorded cash of each day by currency. Raises ``UNREADABLE``."""
    path = account.audit_db
    if "cash" not in table_columns(path, "currency_exposure"):
        return {}
    found = table_rows(
        path,
        "currency_exposure",
        "SELECT session_date, currency, cash FROM currency_exposure "
        "WHERE strategy_name = '' AND cash IS NOT NULL ORDER BY session_date",
    )
    days: dict[date, dict[str, Decimal]] = {}
    for day, currency, cash in found:
        amount = number_of(cash)
        if amount is None:
            msg = f"cash that is not a number: {cash}"
            raise ValueError(msg)
        if str(currency) != "BASE":
            days.setdefault(date.fromisoformat(str(day)), {})[str(currency)] = amount
    return days


def read_cash(account: Account, view: ProcessView) -> Cash:
    """What IBKR last said to the running process, else the cash of the newest recorded day."""
    values = None if view.live is None else view.live.account
    if values is not None and values.cash:
        amounts = {}
        for currency, text in values.cash.items():
            if currency == "BASE":
                continue
            amount = number_of(text)
            if amount is None:
                return Cash(None, "", problems=(f"IBKR gave no usable figure for the cash in {currency}.",))
            amounts[currency] = amount
        return Cash(amounts, "As IBKR reports it now.", live=True)
    try:
        days = read_cash_by_day(account)
    except UNREADABLE as exc:
        return Cash(None, "", problems=(problem(account.audit_db.name, exc),))
    if not days:
        return Cash(None, "No cash is recorded yet.")
    day = max(days)
    return Cash(days[day], f"As last recorded, for {day_words(day)}.")
