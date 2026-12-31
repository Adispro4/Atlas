"""What the strategies of an account did: today's signals, closings, and the last drift check.

Read-only, from ``strategy_signals`` and ``order_audit`` in the audit database and
``strategy_trades`` and ``drift_sessions`` in the state database. As in ``store.py``,
a file or table that is not there gives nothing. Readers raise ``UNREADABLE``, and
the page says which file it could not read.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from src.core.performance import Fill
from src.dashboard.store import table_columns, table_rows


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from pathlib import Path

    from src.dashboard.settings import Account


__all__: list[str] = [
    "OUTCOME_WORDS",
    "UNREADABLE",
    "DriftCheck",
    "SignalRow",
    "SignalsDay",
    "known_names",
    "read_drift_check",
    "read_fills",
    "read_signals",
    "read_signals_day",
]

UNREADABLE = (sqlite3.Error, OSError, ValueError, TypeError, ArithmeticError)
_NEW_YORK = ZoneInfo("America/New_York")
_NEWEST_ROWS = 5000
"""Enough for a day of a ranked list."""

OUTCOME_WORDS = {
    "submitted": "Order sent",
    "rejected": "Refused",
    "no_signal": "No signal",
    "no_delta": "No change needed",
    "no_action": "No change needed",
    "skipped": "Held back",
    "failed": "Failed",
    "missed": "Not run",
    "waiting": "Waits for sales to fill",
    "queued": "Waits to be ranked",
    "validation_error": "Refused as invalid",
    "submit_failed": "Could not be sent",
    "audit_write_failed": "Not sent, the record could not be saved",
    "aborted_kill_switch": "Stopped by the kill switch",
}
_NOT_ASKED = frozenset({"missed", "failed", "skipped"})
_NO_CHANGE = frozenset({"no_signal", "no_delta", "no_action"})


@dataclass(frozen=True)
class SignalRow:
    """A row of ``strategy_signals``."""

    at: datetime
    strategy_name: str
    symbol: str | None
    signal: int | None
    target: float | None
    outcome: str
    reason: str | None
    order_id: int | None
    rebalance_id: str | None

    @property
    def wanted(self) -> str:
        """What the strategy wanted, in words."""
        if self.target is not None:
            if not self.target:
                return "Close"
            return f"Hold {abs(self.target):g} {'short' if self.target < 0 else 'long'}"
        if self.signal:
            return "Buy" if self.signal > 0 else "Sell"
        return "No change"

    @property
    def outcome_words(self) -> str:
        return OUTCOME_WORDS.get(self.outcome, self.outcome)

    @property
    def answered(self) -> bool:
        """Whether the strategy was asked and gave a usable answer."""
        return self.signal is not None or self.target is not None or self.outcome not in _NOT_ASKED

    @property
    def wants_change(self) -> bool:
        return self.outcome not in _NO_CHANGE and (self.target is not None or bool(self.signal))


@dataclass(frozen=True)
class SignalsDay:
    """The newest day of signals, and where on the way to a filled order some got lost."""

    day: date
    strategies: int
    ran: int
    wanted: int
    sent: int
    filled: int
    not_run: tuple[str, ...]
    not_sent: tuple[str, ...]
    not_filled: tuple[str, ...]


@dataclass(frozen=True)
class DriftCheck:
    """The last row of ``drift_sessions`` of one strategy."""

    day: date
    fall: float
    highest_on: date | None
    look_limit: float | None
    act_limit: float | None
    level: int


def read_signals(account: Account, strategy: str | None = None, limit: int = _NEWEST_ROWS) -> list[SignalRow]:
    """The newest signals, newest first. Raises ``UNREADABLE``."""
    path = account.audit_db
    columns = table_columns(path, "strategy_signals")
    if not columns:
        return []
    rebalance = "rebalance_id" if "rebalance_id" in columns else "NULL"
    where, values = ("", ()) if strategy is None else ("WHERE strategy_name = ?", (strategy,))
    found = table_rows(
        path,
        "strategy_signals",
        "SELECT recorded_at, strategy_name, symbol, signal, target_quantity, outcome, reason, order_id, "  # noqa: S608
        f"{rebalance} FROM strategy_signals {where} ORDER BY id DESC LIMIT ?",
        (*values, limit),
    )
    return [
        SignalRow(
            _moment(at),
            str(name),
            None if symbol is None else str(symbol),
            None if signal is None else int(str(signal)),
            None if target is None else float(str(target)),
            str(outcome),
            None if reason is None else str(reason),
            None if order is None else int(str(order)),
            None if rebalance_id is None else str(rebalance_id),
        )
        for at, name, symbol, signal, target, outcome, reason, order, rebalance_id in found
    ]


def read_signals_day(account: Account) -> SignalsDay | None:
    """The signals of the newest day in New York, ``None`` if there is none. Raises ``UNREADABLE``."""
    rows = read_signals(account)
    if not rows:
        return None
    day = max(row.at.astimezone(_NEW_YORK).date() for row in rows)
    # Oldest first, so that of two rows for one order the later one counts, as after a buy that waited for sells.
    today = [row for row in reversed(rows) if row.at.astimezone(_NEW_YORK).date() == day]
    latest: dict[object, SignalRow] = {}
    for number, row in enumerate(today):
        key = (row.strategy_name, row.symbol, row.rebalance_id) if row.rebalance_id else number
        latest[key] = row
    names = dict.fromkeys(row.strategy_name for row in today)
    ran = {row.strategy_name for row in today if row.answered}
    wanted = [row for row in latest.values() if row.wants_change]
    sent = [row for row in wanted if row.outcome == "submitted"]
    orders = _orders(account.audit_db, [row.order_id for row in sent if row.order_id is not None])
    not_filled = [(row, orders.get(row.order_id or -1)) for row in sent]
    not_filled = [(row, order) for row, order in not_filled if order is None or order[0] != "FILLED"]
    return SignalsDay(
        day=day,
        strategies=len(names),
        ran=len(ran),
        wanted=len(wanted),
        sent=len(sent),
        filled=len(sent) - len(not_filled),
        not_run=tuple(
            _why(name, next(row for row in today if row.strategy_name == name)) for name in names if name not in ran
        ),
        not_sent=tuple(_why(_subject(row), row) for row in wanted if row.outcome != "submitted"),
        not_filled=tuple(_unfilled(row, order) for row, order in not_filled),
    )


def _subject(row: SignalRow) -> str:
    return row.strategy_name if row.symbol is None else f"{row.strategy_name}, {row.symbol}"


def _why(subject: str, row: SignalRow) -> str:
    return f"{subject}: {row.outcome_words}" + (f". {row.reason}" if row.reason else "")


def _unfilled(row: SignalRow, order: tuple[str, str | None] | None) -> str:
    if order is None:
        return f"{_subject(row)}: the order is not recorded"
    status, why = order
    text = f"{_subject(row)}: order {status.lower().replace('_', ' ')}"
    return f"{text}. {why}" if why else text


def _orders(path: Path, order_ids: Sequence[int]) -> dict[int, tuple[str, str | None]]:
    """Status and rejection reason of entry orders, not of stops and targets."""
    if not order_ids:
        return {}
    marks = ", ".join("?" * len(order_ids))
    reason = "rejection_reason" if "rejection_reason" in table_columns(path, "order_audit") else "NULL"
    found = table_rows(
        path,
        "order_audit",
        f"SELECT order_id, status, {reason} FROM order_audit "  # noqa: S608 - marks and a column or NULL
        f"WHERE order_id IN ({marks}) AND COALESCE(parent_id, 0) = 0",
        tuple(order_ids),
    )
    return {int(str(order)): (str(status), None if why is None else str(why)) for order, status, why in found}


def read_fills(account: Account, strategy: str, currency: str, day_of: Callable[[str, datetime], date]) -> list[Fill]:
    """The trades of a strategy in *currency*, oldest first. Raises ``UNREADABLE``.

    *day_of* gives the day of a moment at the exchange of a symbol.
    """
    path = account.state_db
    columns = table_columns(path, "strategy_trades")
    if not columns:
        return []
    suffix = currency.lower()

    def column(name: str, otherwise: str = "NULL") -> str:
        return name if name in columns else otherwise

    price_pnl, currency_pnl = column(f"price_pnl_{suffix}"), column(f"currency_pnl_{suffix}")
    commission = column(f"commission_{suffix}")
    if currency == "USD" and "price_pnl_usd" not in columns:
        # From before both currencies were stored, when all was in dollars.
        price_pnl, currency_pnl, commission = "realized_pnl_delta", "0", "commission"
    found = table_rows(
        path,
        "strategy_trades",
        "SELECT symbol, trade_time, side, quantity, fill_price, perm_id, "  # noqa: S608 - column names or constants
        f"{commission}, {price_pnl}, {currency_pnl}, {column('exit_reason')}, {column('currency', repr('USD'))}, "
        f"{column('price_unknown', '0')} FROM strategy_trades WHERE strategy_name = ? ORDER BY id",
        (strategy,),
    )
    return [
        Fill(
            symbol=str(symbol),
            day=day_of(str(symbol), _moment(at)),
            bought=str(side).upper() == "BUY",
            quantity=_amount(quantity),
            price=_amount(price),
            order=int(str(order)),
            commission=_money(paid),
            price_pnl=_money(gained),
            currency_pnl=_money(rate_gained),
            reason=None if reason is None else str(reason),
            currency=str(listing),
            estimated=bool(unknown),
        )
        for symbol, at, side, quantity, price, order, paid, gained, rate_gained, reason, listing, unknown in found
    ]


def read_drift_check(account: Account, strategy: str) -> DriftCheck | None:
    """Raises ``UNREADABLE``."""
    found = table_rows(
        account.state_db,
        "drift_sessions",
        "SELECT session_date, fall, highest_on, look_limit, act_limit, level FROM drift_sessions "
        "WHERE strategy_name = ? ORDER BY id DESC LIMIT 1",
        (strategy,),
    )
    if not found:
        return None
    day, fall, highest, look, act, level = found[0]
    return DriftCheck(
        date.fromisoformat(str(day)),
        float(str(fall)),
        None if highest is None else date.fromisoformat(str(highest)),
        None if look is None else float(str(look)),
        None if act is None else float(str(act)),
        int(str(level)),
    )


def known_names(account: Account) -> set[str]:
    """Every strategy that a database of the account says something about. An unreadable one adds nothing."""
    tables = (
        (account.audit_db, "strategy_equity"),
        (account.audit_db, "strategy_signals"),
        (account.state_db, "strategy_positions"),
        (account.state_db, "strategy_trades"),
        (account.state_db, "strategy_state"),
    )
    names: set[str] = set()
    for path, table in tables:
        try:
            rows = table_rows(path, table, f"SELECT DISTINCT strategy_name FROM {table}")  # noqa: S608 - fixed names
        except UNREADABLE:
            continue  # said by the part of the page that reads this table
        names.update(str(row[0]) for row in rows)
    return names


def _moment(value: object) -> datetime:
    moment = datetime.fromisoformat(str(value))
    if moment.tzinfo is None:
        msg = f"time without a time zone: {value}"
        raise ValueError(msg)
    return moment


def _amount(value: object) -> Decimal:
    number = float(str(value))
    if not math.isfinite(number):
        msg = f"number that is not finite: {value}"
        raise ValueError(msg)
    return Decimal(str(number))


def _money(value: object) -> Decimal | None:
    return None if value is None else _amount(value)
