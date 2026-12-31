"""Rows of equity, signals, orders and trades in the databases that ``live.py`` makes."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from src.execution.orders.execution import _ORDER_AUDIT_DDL
from tests.unit.dashboard.trading_helpers import sql


if TYPE_CHECKING:
    from pathlib import Path


INITIAL = 100000.0


def weekdays(count: int, end: date) -> list[date]:
    """The last *count* weekdays up to *end*, oldest first."""
    found: list[date] = []
    day = end
    while len(found) < count:
        if day.weekday() < 5:
            found.append(day)
        day -= timedelta(days=1)
    return found[::-1]


def add_portfolio_day(
    audit: Path,
    day: date,
    profit: float,
    *,
    currency: str = "GBP",
    exposure: float = 0.0,
    initial: float = INITIAL,
) -> None:
    sql(
        audit,
        "INSERT OR REPLACE INTO portfolio_equity (session_date, currency, as_of, equity, initial_equity, price_pnl, "
        "currency_pnl, commission, exposure, broker_net_liquidation) VALUES (?, ?, ?, ?, ?, ?, 0, 0, ?, NULL)",
        day.isoformat(),
        currency,
        datetime.now(UTC).isoformat(),
        initial + profit,
        initial,
        profit,
        exposure,
    )


def add_strategy_day(  # noqa: PLR0913 - one argument for each column
    audit: Path,
    name: str,
    day: date,
    profit: float,
    *,
    currency: str = "GBP",
    allocated: float | None = 20000.0,
    exposure: float = 0.0,
    open_profit: float = 0.0,
    positions: int = 0,
) -> None:
    sql(
        audit,
        "INSERT OR REPLACE INTO strategy_equity (session_date, strategy_name, currency, as_of, realized_pnl, "
        "unrealized_pnl, price_pnl, currency_pnl, commission, exposure, market_value, open_positions, allocated) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?, ?, ?)",
        day.isoformat(),
        name,
        currency,
        datetime.now(UTC).isoformat(),
        profit - open_profit,
        open_profit,
        profit,
        exposure,
        exposure,
        positions,
        allocated,
    )


def add_signal(  # noqa: PLR0913 - one argument for each column
    audit: Path,
    name: str,
    outcome: str,
    *,
    symbol: str | None = "AAPL",
    signal: int | None = None,
    target: float | None = None,
    reason: str | None = None,
    order_id: int | None = None,
    rebalance_id: str | None = None,
    at: datetime | None = None,
) -> None:
    sql(
        audit,
        "INSERT INTO strategy_signals (recorded_at, strategy_name, strategy_type, symbol, signal, target_quantity, "
        "outcome, reason, order_id, rebalance_id) VALUES (?, ?, 'single_symbol', ?, ?, ?, ?, ?, ?, ?)",
        (at or datetime.now(UTC)).isoformat(),
        name,
        symbol,
        signal,
        target,
        outcome,
        reason,
        order_id,
        rebalance_id,
    )


def add_order(
    audit: Path,
    name: str,
    order_id: int,
    *,
    symbol: str = "AAPL",
    status: str = "FILLED",
    order_type: str = "LMT",
    parent: int = 0,
    price: float = 100.0,
) -> None:
    now = datetime.now(UTC).isoformat()
    sql(audit, _ORDER_AUDIT_DDL)
    sql(
        audit,
        "INSERT INTO order_audit (order_id, strategy_name, symbol, action, order_type, quantity, limit_price, "
        "aux_price, status, filled_qty, remaining_qty, parent_id, timeframe, created_at, last_updated_at) "
        "VALUES (?, ?, ?, 'BUY', ?, 10, ?, ?, ?, 0, 10, ?, '1 day', ?, ?)",
        order_id,
        name,
        symbol,
        order_type,
        price if order_type == "LMT" else None,
        price if order_type == "STP" else None,
        status,
        parent,
        now,
        now,
    )


def add_trade(  # noqa: PLR0913 - one argument for each column
    state: Path,
    name: str,
    when: datetime,
    side: str,
    quantity: float,
    price: float,
    *,
    symbol: str = "AAPL",
    pnl: float = 0.0,
    fee: float = 1.0,
    reason: str | None = None,
) -> None:
    sql(
        state,
        "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
        "commission, exit_reason, currency, price_pnl_gbp, currency_pnl_gbp, price_pnl_usd, currency_pnl_usd, "
        "commission_gbp, commission_usd) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, 'USD', ?, 0, ?, 0, ?, ?)",
        name,
        symbol,
        when.isoformat(),
        side,
        quantity,
        price,
        fee,
        reason,
        pnl,
        pnl * 2,
        fee,
        fee * 2,
    )


def add_position(state: Path, name: str, symbol: str = "AAPL", quantity: float = 10.0) -> None:
    now = datetime.now(UTC).isoformat()
    sql(
        state,
        "INSERT INTO strategy_positions (strategy_name, symbol, side, quantity, avg_entry_price, entry_time, "
        "last_update_time, currency) VALUES (?, ?, 'long', ?, 101.5, ?, ?, 'USD')",
        name,
        symbol,
        quantity,
        now,
        now,
    )
