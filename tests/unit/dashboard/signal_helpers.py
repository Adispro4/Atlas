"""Signals, orders, fills and log lines of the paper account, written into the tables that ``live.py`` makes."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from src.execution.orders.execution import _ORDER_AUDIT_DDL
from src.execution.state.history import HistoryStore, TradingTerms
from src.strategy.models import SignalMetadata, SignalOutput
from tests.unit.dashboard.trading_helpers import sql
from tests.unit.dashboard.workspace import make_databases


if TYPE_CHECKING:
    from pathlib import Path

    from src.dashboard.settings import Account


DAY = datetime(2026, 3, 18, 13, 5, tzinfo=UTC)
"""A Wednesday at 09:05 in New York, before the open."""


def signal_of(value: int = 1, size: float = 100.0, stop: float = 93.0, target: float = 108.0) -> SignalOutput:
    metadata = SignalMetadata(stop_loss_price=stop, take_profit_price=target)
    return SignalOutput(signal=value, confidence=0.8, target_position_size=size, metadata=metadata)


class Records:
    """Writes what a trading process would write."""

    def __init__(self, account: Account) -> None:
        self.account = account
        account.audit_db.parent.mkdir(parents=True, exist_ok=True)
        make_databases(account.state_db, account.audit_db, positions=0)
        with closing(sqlite3.connect(account.audit_db)) as connection, connection:
            connection.execute(_ORDER_AUDIT_DDL)
        terms = TradingTerms(25000, 100000, None, "GBP")  # type: ignore[arg-type]
        self.history = HistoryStore(account.audit_db, {"trend": "release-1"}, lambda _name: terms)
        self._order_id = 0

    def signal(
        self, outcome: str, *, at: datetime = DAY, name: str = "trend", symbol: str | None = "AAPL", **values: Any
    ) -> None:
        self.history.record_signal(name, outcome, symbol=symbol, **values)
        sql(
            self.account.audit_db,
            "UPDATE strategy_signals SET recorded_at = ? WHERE id = (SELECT MAX(id) FROM strategy_signals)",
            at.isoformat(),
        )

    def order(  # noqa: PLR0913 - one argument for each column
        self,
        *,
        at: datetime = DAY,
        name: str = "trend",
        symbol: str = "AAPL",
        action: str = "BUY",
        kind: str = "LMT",
        quantity: float = 100.0,
        status: str = "FILLED",
        filled: float | None = None,
        parent: int = 0,
        price: float | None = 100.0,
        stop: float | None = None,
        rebalance: str | None = None,
        reason: str | None = None,
        error: tuple[int, str] | None = None,
        order_id: int | None = None,
    ) -> int:
        """Add an order and return its order ID. Its permanent ID is 900000 more."""
        self._order_id = order_id or self._order_id + 1
        number = self._order_id
        done = (quantity if status.endswith("FILLED") else 0.0) if filled is None else filled
        sql(
            self.account.audit_db,
            "INSERT INTO order_audit (order_id, perm_id, strategy_name, symbol, action, order_type, quantity, "
            "limit_price, aux_price, status, filled_qty, remaining_qty, avg_fill_price, parent_id, timeframe, "
            "error_code, rejection_reason, rebalance_id, exit_reason, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '1 day', ?, ?, ?, ?, ?, ?)",
            number,
            900000 + number,
            name,
            symbol,
            action,
            kind,
            quantity,
            price if kind in ("LMT", "STP LMT") else None,
            stop or (price if kind == "STP" else 1.7976931348623157e308),
            status,
            done,
            quantity - done,
            0.0,
            parent,
            error[0] if error else None,
            error[1] if error else None,
            rebalance,
            reason,
            at.isoformat(),
            (at + timedelta(minutes=25)).isoformat(),
        )
        return number

    def fill(
        self,
        order_id: int,
        quantity: float,
        price: float,
        *,
        at: datetime = DAY + timedelta(minutes=25),
        name: str = "trend",
        symbol: str = "AAPL",
        side: str = "BUY",
        perm_id: int | None = None,
    ) -> None:
        sql(
            self.account.state_db,
            "INSERT INTO strategy_trades (strategy_name, symbol, trade_time, side, quantity, fill_price, perm_id, "
            "commission, currency, commission_currency) VALUES (?, ?, ?, ?, ?, ?, ?, 1.25, 'USD', 'USD')",
            name,
            symbol,
            at.isoformat(),
            side,
            quantity,
            price,
            perm_id if perm_id is not None else 900000 + order_id,
        )


def log_record(at: datetime, message: str, level: str = "INFO", **more: Any) -> str:
    """A line as ``StructuredJSONFormatter`` writes it."""
    return json.dumps({"timestamp": at.isoformat(), "level": level, "domain": "[X]", "message": message, **more})


def write_log(path: Path, *lines: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
