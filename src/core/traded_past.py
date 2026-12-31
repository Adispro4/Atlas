"""What a release did in an account, read from its databases, so that a backtest can start from there.

Live trading writes these databases. Backtest code never opens them: it gets
the ``TradedPast`` that ``read_traded_past()`` returns.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

from src.core.const import STOP_ENTRY_TYPES, WORKING_ORDER_STATUSES
from src.core.position_sizes import Scaled
from src.core.precision import to_execution_decimal
from src.core.releases import ReleaseError, open_read_only


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence
    from pathlib import Path


__all__: list[str] = ["DayTerms", "HeldLot", "HeldPosition", "OutsideClose", "TradedPast", "read_traded_past"]

_NEW_YORK = ZoneInfo("America/New_York")
_ZERO = Decimal(0)
_ONE = Decimal(1)
_OUTSIDE_REASONS = ("operator", "kill_switch", "outside")
"""Exit reasons of closings that the strategy did not decide."""


@dataclass(frozen=True)
class DayTerms:
    """What the strategy could work with on one morning. Amounts are in the currency of the limits (USD)."""

    capital: Decimal
    capital_after_sells: Decimal
    """For the buys of a rebalance that had to wait for its sells."""
    account_equity: Decimal
    entry_block: str | None = None
    """Why it could not open or enlarge a position."""
    not_run: str | None = None
    """Why live trading did not ask it, or could not use its answer."""
    size_factor: Decimal = _ONE
    """The share of the full size that new positions got, see ``position_sizes.py``."""


@dataclass(frozen=True)
class HeldLot:
    """Shares bought or sold short together, as far as they are still held."""

    quantity: Decimal
    price: Decimal
    day: date
    commission: Decimal


@dataclass(frozen=True)
class HeldPosition:
    """A position before the first day."""

    symbol: str
    sign: int
    opened: date
    lots: Sequence[HeldLot]
    brackets: Sequence[tuple[Decimal, Decimal, Decimal]]
    """Quantity, stop-loss and target of each pair of orders at the broker."""
    smaller: Scaled | None = None
    """What the strategy had wanted, if the position was opened smaller than that."""


@dataclass(frozen=True)
class OutsideClose:
    """Shares that the operator or the kill switch closed, or that were found missing at IBKR."""

    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    reason: str


@dataclass(frozen=True)
class TradedPast:
    """The days on which a release traded, and what it began with."""

    start: date
    terms: Mapping[date, DayTerms]
    """For each day with a record of the strategy, in order."""
    positions: Sequence[HeldPosition] = ()
    outside_closes: Mapping[date, Sequence[OutsideClose]] = field(default_factory=dict)
    stop_entries: Mapping[date, bool] = field(default_factory=dict)
    """Earlier days on which it sent an entry that waits for a level, and whether any of it filled."""

    def terms_on(self, day: date) -> DayTerms:
        """The terms of *day*. Without a record they are those before it, and the strategy did not run."""
        if day in self.terms:
            return self.terms[day]
        before = max((known for known in self.terms if known < day), default=self.start)
        last = self.terms[before]
        return DayTerms(
            last.capital,
            last.capital,
            last.account_equity,
            not_run="live trading has no record of a run",
            size_factor=last.size_factor,
        )


def read_traded_past(
    name: str, release_id: str, state_db: Path, audit_db: Path, *, base_currency: str, start: date | None = None
) -> TradedPast:
    """Read what the release *release_id* did under *name*, from its first day or from *start*.

    The position on the first day may come from an earlier release of the same
    name. Days on which Atlas counted in another currency than *base_currency*
    are left out. Raises ``ReleaseError`` if there is nothing to read.
    """
    try:
        with closing(open_read_only(audit_db)) as connection:
            connection.row_factory = sqlite3.Row
            signals = connection.execute(
                "SELECT recorded_at, outcome, reason, signal, target_quantity, capital, account_equity, entry_block, "
                "base_currency "
                "FROM strategy_signals WHERE strategy_name = ? AND release_id = ? ORDER BY id",
                (name, release_id),
            ).fetchall()
            wishes = connection.execute(
                "SELECT recorded_at, symbol, target_quantity FROM strategy_signals "
                "WHERE strategy_name = ? AND target_quantity IS NOT NULL ORDER BY id",
                (name,),
            ).fetchall()
            orders = connection.execute(
                "SELECT symbol, order_type, quantity, limit_price, aux_price, status, parent_id, created_at, "
                "last_updated_at FROM order_audit WHERE strategy_name = ? AND COALESCE(parent_id, 0) != 0 ORDER BY id",
                (name,),
            ).fetchall()
            stop_entries = connection.execute(
                "SELECT created_at, filled_qty FROM order_audit WHERE strategy_name = ? "
                "AND COALESCE(parent_id, 0) = 0 AND order_type IN (?, ?)",
                (name, *STOP_ENTRY_TYPES),
            ).fetchall()
        with closing(open_read_only(state_db)) as connection:
            connection.row_factory = sqlite3.Row
            trades = connection.execute(
                "SELECT symbol, trade_time, side, quantity, fill_price, commission, exit_reason "
                "FROM strategy_trades WHERE strategy_name = ? ORDER BY id",
                (name,),
            ).fetchall()
            sizes = _size_changes(connection, name)
    except sqlite3.Error as exc:
        msg = f"the databases of the account cannot be read ({state_db}, {audit_db}: {exc})"
        raise ReleaseError(msg) from exc

    terms = _terms(
        (
            row
            for row in signals
            if (start is None or _day(row["recorded_at"]) >= start) and row["base_currency"] in (None, base_currency)
        ),
        sizes,
    )
    if not terms:
        msg = f"release {release_id} of {name} has not traded{f' since {start}' if start else ''} in this account"
        raise ReleaseError(msg)
    first = min(terms)
    outside: dict[date, list[OutsideClose]] = defaultdict(list)
    for row in trades:
        if row["exit_reason"] in _OUTSIDE_REASONS and _day(row["trade_time"]) >= first:
            outside[_day(row["trade_time"])].append(
                OutsideClose(
                    row["symbol"],
                    row["side"],
                    to_execution_decimal(row["quantity"]),
                    to_execution_decimal(row["fill_price"]),
                    row["exit_reason"],
                )
            )
    before = [row for row in trades if _day(row["trade_time"]) < first]
    held = [_with_wanted(position, wishes, sizes, first) for position in _positions(before, orders, first)]
    waited: dict[date, bool] = {}
    for row in stop_entries:
        if (day := _day(row["created_at"])) < first:
            waited[day] = waited.get(day, False) or bool(row["filled_qty"])
    return TradedPast(first, terms, held, dict(outside), waited)


def _day(moment: str) -> date:
    return datetime.fromisoformat(moment).astimezone(_NEW_YORK).date()


def _size_changes(connection: sqlite3.Connection, name: str) -> list[tuple[datetime, Decimal]]:
    """Since when new positions had which share of the full size. A database from before half size has none."""
    if not connection.execute("SELECT 1 FROM sqlite_master WHERE name = 'size_changes'").fetchone():
        return []
    rows = connection.execute(
        "SELECT changed_at, factor FROM size_changes WHERE strategy_name = ? ORDER BY id", (name,)
    ).fetchall()
    return [(datetime.fromisoformat(when), Decimal(str(factor))) for when, factor in rows]


def _factor_at(moment: datetime, sizes: Sequence[tuple[datetime, Decimal]]) -> Decimal:
    return next((factor for when, factor in reversed(sizes) if when <= moment), _ONE)


def _with_wanted(
    position: HeldPosition, wishes: Iterable[sqlite3.Row], sizes: Sequence[tuple[datetime, Decimal]], first: date
) -> HeldPosition:
    """Add what the strategy had wanted, if the position was opened while its new positions were smaller."""
    held = position.sign * sum((lot.quantity for lot in position.lots), _ZERO)
    opening: datetime | None = None
    newest = _ZERO
    for row in wishes:
        when, wanted = datetime.fromisoformat(row["recorded_at"]), to_execution_decimal(row["target_quantity"])
        in_time = position.opened <= _day(row["recorded_at"]) < first
        if in_time and row["symbol"] == position.symbol and wanted * position.sign > _ZERO:
            newest, opening = wanted, opening or when
    factor = _factor_at(opening, sizes) if opening is not None else _ONE
    if factor == _ONE or newest == held:
        return position
    return replace(position, smaller=Scaled(held, newest, factor))


def _terms(signals: Iterable[sqlite3.Row], sizes: Sequence[tuple[datetime, Decimal]]) -> dict[date, DayTerms]:
    """The terms of each day from its first signal that knows the capital."""
    by_day: dict[date, list[sqlite3.Row]] = defaultdict(list)
    for row in signals:
        by_day[_day(row["recorded_at"])].append(row)
    terms: dict[date, DayTerms] = {}
    known: DayTerms | None = None
    for day, rows in by_day.items():
        factor = _factor_at(datetime.fromisoformat(rows[0]["recorded_at"]), sizes)
        with_capital = [row for row in rows if row["capital"] is not None]
        if with_capital:
            first, last = with_capital[0], with_capital[-1]
            known = DayTerms(
                capital=to_execution_decimal(first["capital"]),
                capital_after_sells=to_execution_decimal(last["capital"]),
                account_equity=to_execution_decimal(first["account_equity"]),
                entry_block=first["entry_block"],
                not_run=_why_not_run(rows),
                size_factor=factor,
            )
        elif known is None:
            continue  # nothing is known about the capital yet, so the comparison starts later
        else:
            reason = _why_not_run(rows) or "its capital was not known"
            known = DayTerms(known.capital, known.capital, known.account_equity, not_run=reason, size_factor=factor)
        terms[day] = known
    return terms


def _why_not_run(rows: Sequence[sqlite3.Row]) -> str | None:
    """Why the strategy gave no usable answer. ``None`` if at least one row is an answer."""
    for row in rows:
        asked = row["signal"] is not None or row["target_quantity"] is not None
        if row["outcome"] not in {"missed", "failed"} and (asked or row["outcome"] != "skipped"):
            return None
    return rows[0]["reason"] or str(rows[0]["outcome"])


def _positions(trades: Sequence[sqlite3.Row], orders: Sequence[sqlite3.Row], first: date) -> list[HeldPosition]:
    """What the *trades* before the *first* day left, and the orders that protected it then."""
    lots: dict[str, list[HeldLot]] = defaultdict(list)
    signs: dict[str, int] = {}
    opened: dict[str, date] = {}
    for row in trades:
        symbol, held = row["symbol"], lots[row["symbol"]]
        sign = 1 if row["side"] == "BUY" else -1
        left = quantity = to_execution_decimal(row["quantity"])
        while held and signs[symbol] != sign and left:  # shares bought first are sold first
            lot = held.pop(0)
            if lot.quantity > left:
                rest = lot.quantity - left
                held.insert(0, HeldLot(rest, lot.price, lot.day, lot.commission * rest / lot.quantity))
            left -= min(lot.quantity, left)
        if left:
            day, commission = _day(row["trade_time"]), to_execution_decimal(row["commission"])
            if not held:
                signs[symbol], opened[symbol] = sign, day
            held.append(HeldLot(left, to_execution_decimal(row["fill_price"]), day, commission * left / quantity))
    return [
        HeldPosition(symbol, signs[symbol], opened[symbol], held, _brackets(orders, symbol, first))
        for symbol, held in lots.items()
        if held
    ]


def _brackets(orders: Sequence[sqlite3.Row], symbol: str, first: date) -> list[tuple[Decimal, Decimal, Decimal]]:
    """Quantity, stop-loss and target of the pairs that worked at the start of the *first* day."""
    morning = datetime.combine(first, time(), _NEW_YORK)
    pairs: dict[Any, dict[str, sqlite3.Row]] = defaultdict(dict)
    for row in orders:
        ended = row["status"] not in WORKING_ORDER_STATUSES
        if (
            row["symbol"] == symbol
            and datetime.fromisoformat(row["created_at"]) < morning
            and not (ended and datetime.fromisoformat(row["last_updated_at"]) < morning)
        ):
            pairs[row["parent_id"]][row["order_type"]] = row
    return [
        (
            to_execution_decimal(pair["STP"]["quantity"]),
            to_execution_decimal(pair["STP"]["aux_price"]),
            to_execution_decimal(pair["LMT"]["limit_price"]),
        )
        for pair in pairs.values()
        if {"STP", "LMT"} <= set(pair)
    ]
