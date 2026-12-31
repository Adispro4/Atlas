"""Prices that IBKR did not report, and what follows once the operator enters them from the statement.

A position that changed outside Atlas is booked with an estimate if IBKR does
not say at what price. Such a trade stays an open finding until its price is entered.
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING

from src.core.currency import VIEW_CURRENCIES
from src.core.errors import StateError
from src.core.precision import to_execution_decimal
from src.execution.state.state import _write_position


if TYPE_CHECKING:
    from collections.abc import Mapping
    from decimal import Decimal
    from pathlib import Path

    from src.execution.orders.execution import SavedEntry


__all__: list[str] = ["OpenPrice", "enter_price", "enter_price_while_stopped", "open_prices"]


@dataclass(frozen=True)
class OpenPrice:
    """A trade of which only an estimated price is known."""

    trade_id: int
    strategy_name: str
    symbol: str
    when: datetime
    side: str
    quantity: Decimal
    estimate: Decimal
    currency: str

    def __str__(self) -> str:
        return (
            f"trade {self.trade_id}: {self.strategy_name}, {self.side} {self.quantity.normalize():f} {self.symbol}, "
            f"found on {self.when:%d %B %Y at %H:%M} UTC, counted with {self.estimate} {self.currency} so far"
        )


def open_prices(conn: sqlite3.Connection) -> list[OpenPrice]:
    """Every trade whose price is still missing, oldest first."""
    rows = conn.execute(
        "SELECT id, strategy_name, symbol, trade_time, side, quantity, fill_price, currency "
        "FROM strategy_trades WHERE price_unknown = 1 ORDER BY id"
    )
    return [
        OpenPrice(
            trade_id,
            name,
            symbol,
            datetime.fromisoformat(when),
            side,
            to_execution_decimal(quantity),
            to_execution_decimal(price),
            currency,
        )
        for trade_id, name, symbol, when, side, quantity, price, currency in rows
    ]


class _RatesOfTheTrade:
    """Gives a ledger the exchange rates that one trade was booked with."""

    def __init__(self, currency: str) -> None:
        self.currency = currency
        self.rates: Mapping[str, Decimal] = {}

    def currency_of(self, _symbol: str) -> str:
        return self.currency

    def in_views(self, _currency: str) -> Mapping[str, Decimal]:
        return self.rates


def enter_price(conn: sqlite3.Connection, trade_id: int, price: Decimal) -> tuple[str, str, SavedEntry]:
    """Set the price of a trade that has only an estimate, and work out everything that follows from it.

    A price of zero is right for shares from a split. Returns the strategy,
    the symbol, and the position for the ledger of a running process. Raises
    ``StateError`` if there is no such trade or its position cannot be worked out.
    """
    found = next((item for item in open_prices(conn) if item.trade_id == trade_id), None)
    if found is None:
        msg = f"trade {trade_id} does not exist, or its price is known already"
        raise StateError(msg)
    name, symbol = found.strategy_name, found.symbol
    entry, changes = _worked_out(conn, found, price)
    position = entry[0]
    held = conn.execute(
        "SELECT quantity, entry_time, perm_id, close_reason, sec_type FROM strategy_positions "
        "WHERE strategy_name = ? AND symbol = ?",
        (name, symbol),
    ).fetchone()
    if held is None or position is None or to_execution_decimal(held[0]) != position.quantity:
        msg = (
            f"the trades of {name} in {symbol} do not add up to its position, because an older version of Atlas "
            "changed the position without a trade. Its price cannot be entered"
        )
        raise StateError(msg)
    position = replace(
        position,
        entry_time=datetime.fromisoformat(held[1]),
        perm_id=held[2],
        close_reason=held[3],
        sec_type=held[4] or "STK",
    )
    with conn:
        conn.executemany(
            "UPDATE strategy_trades SET realized_pnl_delta = ?, price_pnl_gbp = ?, currency_pnl_gbp = ?, "
            "price_pnl_usd = ?, currency_pnl_usd = ? WHERE id = ?",
            changes,
        )
        conn.execute(
            "UPDATE strategy_trades SET fill_price = ?, price_unknown = 0 WHERE id = ?", (float(price), trade_id)
        )
        _write_position(conn, position)
    return name, symbol, (position, *entry[1:])


def enter_price_while_stopped(state_db: Path, trade_id: int, price: Decimal) -> None:
    """``enter_price()`` for the command line while Atlas does not run."""
    with closing(sqlite3.connect(state_db)) as conn:
        enter_price(conn, trade_id, price)


def _worked_out(
    conn: sqlite3.Connection, found: OpenPrice, price: Decimal
) -> tuple[SavedEntry, list[tuple[float | int, ...]]]:
    """Go through all trades of the position. Returns how it ends, and the new results of this trade and later ones."""
    from src.execution.orders.execution import VirtualLedger

    name, symbol = found.strategy_name, found.symbol
    rates = _RatesOfTheTrade(found.currency)
    ledger = VirtualLedger(rates)
    changes: list[tuple[float | int, ...]] = []
    rows = conn.execute(
        "SELECT id, trade_time, side, quantity, fill_price, perm_id, gbp_rate, usd_rate FROM strategy_trades "
        "WHERE strategy_name = ? AND symbol = ? ORDER BY id",
        (name, symbol),
    ).fetchall()
    for trade_id, when, side, raw_quantity, raw_price, perm_id, *raw_rates in rows:
        if None in raw_rates:
            msg = f"a trade of {name} in {symbol} has no exchange rate yet. The next start of Atlas asks IBKR for it"
            raise StateError(msg)
        rates.rates = dict(zip(VIEW_CURRENCIES, map(to_execution_decimal, raw_rates), strict=True))
        quantity = to_execution_decimal(raw_quantity)
        taken, before = ledger.get_position(name, symbol).realized_pnl, ledger.realized(name, symbol)
        position = ledger.on_fill(
            strategy_name=name,
            symbol=symbol,
            fill_qty=quantity if side == "BUY" else -quantity,
            fill_price=price if trade_id == found.trade_id else to_execution_decimal(raw_price),
            perm_id=perm_id,
            timestamp=datetime.fromisoformat(when),
        )
        if trade_id < found.trade_id:
            continue
        after = ledger.realized(name, symbol)
        parts = [
            float(part)
            for view in VIEW_CURRENCIES
            for part in (after[view].price - before[view].price, after[view].currency - before[view].currency)
        ]
        changes.append((float(position.realized_pnl - taken), *parts, trade_id))
    return ledger.entry(name, symbol), changes
