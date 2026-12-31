"""Every signal and every order of an account, and which belong together (R36).

Read-only, in the way of ``store.py``: a file, table or column that an older
database does not have gives no value, and one that cannot be read gives a
sentence. A row of the page is an ``Entry``: a signal with its orders, or orders
for which no signal is recorded.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

from src.core.const import STOP_ENTRY_TYPES
from src.core.markets import US
from src.dashboard.log_lines import hide_account_numbers


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

    from src.dashboard.settings import Account


__all__: list[str] = ["Entry", "Fill", "History", "Order", "Signal", "day_of", "read_history"]

_TIMEOUT_SECONDS = 1.0

MOST_SIGNALS = 20000
"""The newest rows that are read, so that the page stays quick after years. It says if rows are left out."""
MOST_ORDERS = 40000
MOST_TRADES = 60000

_EARLY_FILL = timedelta(minutes=2)
"""IBKR's clock may be this much behind ours."""
_DRY_RUN_FILL = timedelta(minutes=1)

_SIGNAL_COLUMNS = (
    "id", "recorded_at", "bar_time", "strategy_name", "symbol", "signal", "target_quantity", "confidence",
    "limit_price", "stop_price", "target_price", "last_price", "outcome", "reason", "order_id", "rebalance_id",
    "release_id", "capital", "account_equity", "entry_block", "base_currency",
)  # fmt: skip
_ORDER_COLUMNS = (
    "id", "order_id", "perm_id", "strategy_name", "symbol", "action", "order_type", "quantity", "limit_price",
    "aux_price", "status", "filled_qty", "avg_fill_price", "parent_id", "error_code", "rejection_reason",
    "rebalance_id", "exit_reason", "created_at", "last_updated_at",
)  # fmt: skip
_TRADE_COLUMNS = (
    "id", "strategy_name", "symbol", "trade_time", "side", "quantity", "fill_price", "perm_id", "commission",
    "commission_currency", "currency", "price_unknown", "exit_reason",
)  # fmt: skip


@dataclass(frozen=True)
class Signal:
    """A row of ``strategy_signals``. See ``src/execution/state/history.py``."""

    number: int
    at: datetime
    bar_time: datetime | None
    strategy_name: str
    symbol: str | None
    signal: int | None
    target_quantity: float | None
    """The signed position that was wanted, not the size of the order."""
    confidence: float | None
    limit_price: float | None
    stop_price: float | None
    target_price: float | None
    last_price: float | None
    outcome: str
    reason: str | None
    order_id: int | None
    rebalance_id: str | None
    release_id: str | None
    capital: float | None
    account_equity: float | None
    entry_block: str | None
    base_currency: str | None


@dataclass(frozen=True)
class Fill:
    """A row of ``strategy_trades``."""

    at: datetime
    side: str
    quantity: float
    price: float
    currency: str
    commission: float | None
    commission_currency: str
    price_unknown: bool


@dataclass(frozen=True)
class Order:
    """A row of ``order_audit``, with its fills."""

    number: int
    order_id: int
    perm_id: int | None
    strategy_name: str
    symbol: str
    action: str
    kind: str
    quantity: float
    filled: float
    status: str
    parent_id: int | None
    limit_price: float | None
    stop_price: float | None
    average_price: float | None
    error_code: int | None
    text: str | None
    """What IBKR or Atlas noted about it."""
    rebalance_id: str | None
    exit_reason: str | None
    created: datetime
    updated: datetime
    fills: tuple[Fill, ...] = ()

    @property
    def protects(self) -> bool:
        """A stop or target that belongs to an entry, not an order of its own."""
        return bool(self.parent_id)

    @property
    def waits_for_level(self) -> bool:
        """An entry that becomes active only once the price has reached ``stop_price``."""
        return not self.protects and self.kind in STOP_ENTRY_TYPES


@dataclass(frozen=True)
class Entry:
    """One row of the page."""

    key: str
    """``s`` and the number of a signal, ``o`` and that of an order without one, ``f`` of a later stop or target."""
    at: datetime
    strategy_name: str
    symbol: str | None
    signal: Signal | None
    orders: tuple[Order, ...]
    waited_since: datetime | None = None
    """When a buy first waited for the sells of its rebalance."""

    @property
    def later_fill(self) -> bool:
        """A stop or target that filled on a day after its entry, shown on that day too."""
        return self.key.startswith("f")


@dataclass(frozen=True)
class History:
    """All that the page can show, newest first."""

    entries: tuple[Entry, ...]
    problems: tuple[str, ...]


def day_of(moment: datetime) -> date:
    """The day in New York, which is the day of a row on the page."""
    return moment.astimezone(US.zone).date()


def read_history(account: Account) -> History:
    """Signals, orders and fills of *account*, matched."""
    problems: list[str] = []
    signal_rows = _read(account.audit_db, "strategy_signals", _SIGNAL_COLUMNS, MOST_SIGNALS, problems)
    order_rows = _read(account.audit_db, "order_audit", _ORDER_COLUMNS, MOST_ORDERS, problems)
    trade_rows = _read(account.state_db, "strategy_trades", _TRADE_COLUMNS, MOST_TRADES, problems)
    signals = [made for row in signal_rows if (made := _signal(row)) is not None]
    orders = [order for row in order_rows if (order := _order(row)) is not None]
    if (bad := len(signal_rows) - len(signals) + len(order_rows) - len(orders)) > 0:
        problems.append(f"{bad} rows of {account.audit_db.name} cannot be read and are not shown.")
    orders = _with_fills(orders, trade_rows)
    if len(signal_rows) >= MOST_SIGNALS:
        problems.append(f"Only the newest {MOST_SIGNALS:,} signals are read. Older ones are not shown.")
        oldest = min((signal.at for signal in signals), default=None)
        orders = [order for order in orders if oldest is None or order.created >= oldest]
    entries = _match(signals, orders)
    entries += _later_fills(entries)
    entries.sort(key=lambda entry: (entry.at, entry.signal.number if entry.signal else 0, entry.key), reverse=True)
    return History(tuple(entries), tuple(dict.fromkeys(problems)))


# ── Reading ──────────────────────────────────────────────────────────────


def _read(path: Path, table: str, columns: tuple[str, ...], most: int, problems: list[str]) -> list[dict[str, object]]:
    """The newest rows of *table*, with ``None`` for a column that it does not have."""
    if not path.exists():
        return []
    try:
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=_TIMEOUT_SECONDS)) as connection:
            known = {str(row[1]) for row in connection.execute("SELECT * FROM pragma_table_info(?)", (table,))}
            if not known:
                return []
            # Only names from the constants above get into the query.
            wanted = ", ".join(name if name in known else f"NULL AS {name}" for name in columns)
            cursor = connection.execute(f"SELECT {wanted} FROM {table} ORDER BY id DESC LIMIT ?", (most,))  # noqa: S608
            return [dict(zip(columns, row, strict=True)) for row in cursor]
    except (sqlite3.Error, OSError) as exc:
        problems.append(f"{path.name} cannot be read: {exc}")
        return []


def _number(value: object) -> float | None:
    """A finite number, or ``None``. IBKR writes the largest float for a price that is not set."""
    if not isinstance(value, int | float) or not math.isfinite(value) or abs(value) >= 1e300:  # noqa: PLR2004
        return None
    return float(value)


def _whole(value: object) -> int | None:
    return value if isinstance(value, int) else None


def _text(value: object) -> str | None:
    return None if value is None or value == "" else str(value)


def _shown(value: object) -> str | None:
    """Text of IBKR or of an error, which may name the account (R42)."""
    text = _text(value)
    return None if text is None else hide_account_numbers(text)


def _moment(value: object) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _signal(row: Mapping[str, object]) -> Signal | None:
    at = _moment(row["recorded_at"])
    number, name, outcome = _whole(row["id"]), _text(row["strategy_name"]), _text(row["outcome"])
    if at is None or number is None or name is None or outcome is None:
        return None
    return Signal(
        number=number,
        at=at,
        bar_time=None if row["bar_time"] is None else _moment(row["bar_time"]),
        strategy_name=name,
        symbol=_text(row["symbol"]),
        signal=_whole(row["signal"]),
        target_quantity=_number(row["target_quantity"]),
        confidence=_number(row["confidence"]),
        limit_price=_number(row["limit_price"]),
        stop_price=_number(row["stop_price"]),
        target_price=_number(row["target_price"]),
        last_price=_number(row["last_price"]),
        outcome=outcome,
        reason=_shown(row["reason"]),
        order_id=_whole(row["order_id"]),
        rebalance_id=_text(row["rebalance_id"]),
        release_id=_text(row["release_id"]),
        capital=_number(row["capital"]),
        account_equity=_number(row["account_equity"]),
        entry_block=_text(row["entry_block"]),
        base_currency=_text(row["base_currency"]),
    )


def _order(row: Mapping[str, object]) -> Order | None:
    created = _moment(row["created_at"])
    number, order_id, quantity = _whole(row["id"]), _whole(row["order_id"]), _number(row["quantity"])
    name, symbol, action = _text(row["strategy_name"]), _text(row["symbol"]), _text(row["action"])
    if created is None or number is None or order_id is None or quantity is None:
        return None
    if name is None or symbol is None or action is None:
        return None
    kind = _text(row["order_type"]) or ""
    average = _number(row["avg_fill_price"])
    return Order(
        number=number,
        order_id=order_id,
        perm_id=_whole(row["perm_id"]),
        strategy_name=name,
        symbol=symbol,
        action=action,
        kind=kind,
        quantity=quantity,
        filled=_number(row["filled_qty"]) or 0.0,
        status=_text(row["status"]) or "UNKNOWN",
        parent_id=_whole(row["parent_id"]),
        limit_price=_number(row["limit_price"]) if kind in ("LMT", "STP LMT") else None,
        stop_price=_number(row["aux_price"]) if kind in STOP_ENTRY_TYPES else None,
        average_price=average if average else None,
        error_code=_whole(row["error_code"]),
        text=_shown(row["rejection_reason"]),
        rebalance_id=_text(row["rebalance_id"]),
        exit_reason=_text(row["exit_reason"]),
        created=created,
        updated=_moment(row["last_updated_at"]) or created,
    )


def _with_fills(orders: list[Order], trades: Iterable[Mapping[str, object]]) -> list[Order]:
    """Each order with the trades that carry its permanent ID."""
    by_id: dict[tuple[int, str, str], list[Fill]] = {}
    for row in trades:
        at, price, quantity = _moment(row["trade_time"]), _number(row["fill_price"]), _number(row["quantity"])
        perm_id = _whole(row["perm_id"])
        if at is None or price is None or quantity is None or not perm_id:
            continue
        currency = _text(row["currency"]) or "USD"
        fill = Fill(
            at=at,
            side=_text(row["side"]) or "",
            quantity=quantity,
            price=price,
            currency=currency,
            commission=_number(row["commission"]),
            commission_currency=_text(row["commission_currency"]) or currency,
            price_unknown=bool(row["price_unknown"]),
        )
        by_id.setdefault((perm_id, str(row["strategy_name"]), str(row["symbol"])), []).append(fill)
    return [replace(order, fills=_fills_of(order, by_id)) for order in orders]


def _fills_of(order: Order, by_id: Mapping[tuple[int, str, str], list[Fill]]) -> tuple[Fill, ...]:
    if not order.perm_id:
        return ()
    found = by_id.get((order.perm_id, order.strategy_name, order.symbol), [])
    since = order.created - _EARLY_FILL
    # A dry run counts its IDs down from -1 again after each start, so the time has to fit too.
    until = order.updated + _DRY_RUN_FILL if order.perm_id < 0 else None
    mine = [fill for fill in found if fill.at >= since and (until is None or fill.at <= until)]
    return tuple(sorted(mine, key=lambda fill: fill.at))


# ── Matching ─────────────────────────────────────────────────────────────


def _match(signals: list[Signal], orders: list[Order]) -> list[Entry]:
    """Signals with their orders, then the orders that no signal claims."""
    signals, waited = _without_waiting(sorted(signals, key=lambda signal: signal.number))
    orders = sorted(orders, key=lambda order: order.number)
    claimed = _claims(signals, orders)
    taken = {order.number for mine in claimed.values() for order in mine}
    entries = [
        Entry(
            key=f"s{signal.number}",
            at=signal.at,
            strategy_name=signal.strategy_name,
            symbol=signal.symbol,
            signal=signal,
            orders=tuple(claimed.get(signal.number, ())),
            waited_since=waited.get(signal.number),
        )
        for signal in signals
    ]
    return entries + _orphans([order for order in orders if order.number not in taken])


def _without_waiting(signals: list[Signal]) -> tuple[list[Signal], dict[int, datetime]]:
    """Drop a ``waiting`` row that a later row of the same buy answers, and keep its time for that row."""
    waiting: dict[tuple[str, str, str | None], Signal] = {}
    answered: set[int] = set()
    since: dict[int, datetime] = {}
    for signal in signals:
        if signal.rebalance_id is None:
            continue
        key = (signal.strategy_name, signal.rebalance_id, signal.symbol)
        if signal.outcome == "waiting":
            waiting[key] = signal
        elif (first := waiting.pop(key, None)) is not None:
            answered.add(first.number)
            since[signal.number] = first.at
    return [signal for signal in signals if signal.number not in answered], since


def _claims(signals: list[Signal], orders: list[Order]) -> dict[int, list[Order]]:
    """The orders of each signal, by its order ID, its rebalance ID and symbol, and the parents of stops and targets."""
    by_order_id = {order.order_id: order for order in orders}
    by_rebalance: dict[tuple[str, str, str], list[Order]] = {}
    for order in orders:
        if order.rebalance_id is not None:
            by_rebalance.setdefault((order.strategy_name, order.rebalance_id, order.symbol), []).append(order)
    claimed: dict[int, list[Order]] = {}
    taken: set[int] = set()
    for signal in signals:
        found: list[Order] = []
        direct = by_order_id.get(signal.order_id) if signal.order_id is not None else None
        if direct is not None and direct.strategy_name == signal.strategy_name:
            found.append(direct)
        if signal.rebalance_id is not None and signal.symbol is not None:
            found += by_rebalance.get((signal.strategy_name, signal.rebalance_id, signal.symbol), [])
        mine = list({order.number: order for order in found if order.number not in taken}.values())
        if mine:
            claimed[signal.number] = mine
            taken.update(order.number for order in mine)
    # Second, so that a stop placed again by a later exit stays with the exit that placed it.
    owner = {order.order_id: number for number, mine in claimed.items() for order in mine if not order.protects}
    for order in orders:
        if order.number not in taken and order.protects and order.parent_id in owner:
            claimed[owner[order.parent_id]].append(order)
    for mine in claimed.values():
        mine.sort(key=lambda order: order.number)
    return claimed


def _orphans(orders: list[Order]) -> list[Entry]:
    """One row for each order without a signal, with its stop and target. Those alone form a row together."""
    heads = {order.order_id: [order] for order in orders if not order.protects}
    loose: dict[tuple[str, str, int | None, datetime], list[Order]] = {}
    for order in orders:
        if not order.protects:
            continue
        if order.parent_id in heads:
            heads[order.parent_id].append(order)
        else:
            key = (order.strategy_name, order.symbol, order.parent_id, order.created)
            loose.setdefault(key, []).append(order)
    return [
        Entry(
            key=f"o{group[0].number}",
            at=group[0].created,
            strategy_name=group[0].strategy_name,
            symbol=group[0].symbol,
            signal=None,
            orders=tuple(group),
        )
        for group in (*heads.values(), *loose.values())
    ]


def _later_fills(entries: list[Entry]) -> list[Entry]:
    """A row of its own for a stop or target that filled on a later day, so that it is found on that day."""
    return [
        Entry(
            key=f"f{order.number}",
            at=order.fills[-1].at if order.fills else order.updated,
            strategy_name=entry.strategy_name,
            symbol=order.symbol,
            signal=None,
            orders=(order,),
        )
        for entry in entries
        for order in entry.orders
        if order.protects
        and (order.filled > 0 or order.fills)
        and day_of(order.fills[-1].at if order.fills else order.updated) != day_of(entry.at)
    ]
