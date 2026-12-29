# Feature: execution-manager-risk-gate
# Task 9.10: Unit tests for on_order_status() fill processing
"""Unit tests for ExecutionManager.on_order_status().

Tests verify:
  - First callback captures perm_id in audit row.
  - Partial fill updates ledger with correct delta.
  - Full fill updates ledger, calls strategy on_fill().
  - Duplicate callback (same perm_id, filled, remaining) skipped (EC-5).
  - strategy.on_fill() exception → WARNING logged, processing continues.
  - Expiry monitor cancelled on full fill.
  - Status transitions: Submitted → Filled, Cancelled, etc.
  - Rejected status: audit updated, no ledger mutation.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_em(tmp_path: Path) -> ExecutionManager:
    """Create a fully wired ExecutionManager for order status tests."""
    config = SystemConfig(
        risk={
            "per_strategy_max_notional_usd": 250000,
            "per_strategy_max_contracts": 10000,
            "max_position_size_usd": 500000,
            "concentration_limit_pct": 100.0,
        },
    )
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    audit_path = tmp_path / "audit.sqlite"
    dispenser = OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=audit_path,
        order_id_dispenser=dispenser,
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    em = ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )
    em.initialize_audit_db()
    return em


def _insert_submitted_order(
    db_path: Path,
    order_id: int,
    *,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    action: str = "BUY",
) -> None:
    """Insert a SUBMITTED order row for testing status callbacks."""
    now_iso = datetime.now(UTC).isoformat()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, "
            "submitted_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                order_id,
                strategy_name,
                symbol,
                action,
                "LMT",
                100.0,
                "SUBMITTED",
                100.0,
                "5 mins",
                now_iso,
                now_iso,
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _get_audit_row(db_path: Path, order_id: int) -> dict[str, Any] | None:
    """Read a single audit row as a dict."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        cursor = conn.execute(
            "SELECT * FROM order_audit WHERE order_id = ?",
            (order_id,),
        )
        row = cursor.fetchone()
        return dict(row) if row else None
    finally:
        conn.close()


def _make_event(  # noqa: PLR0913
    *,
    order_id: int = 100,
    perm_id: int = 55555,
    status: str = "Filled",
    filled: float = 100.0,
    remaining: float = 0.0,
    avg_fill_price: float = 150.0,
    last_fill_price: float = 150.0,
    strategy_name: str = "test_strat",
    symbol: str = "AAPL",
    action: str = "BUY",
) -> dict[str, object]:
    """Build an order_status event dict matching the gateway callback schema."""
    return {
        "type": "order_status",
        "timestamp": datetime.now(UTC),
        "order_id": order_id,
        "perm_id": perm_id,
        "status": status,
        "filled": filled,
        "remaining": remaining,
        "avg_fill_price": avg_fill_price,
        "last_fill_price": last_fill_price,
        "strategy_name": strategy_name,
        "symbol": symbol,
        "action": action,
    }


# ══════════════════════════════════════════════════════════════════════════════
# Audit row updates
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderStatusAudit:
    """Audit row updates from order_status callbacks."""

    def test_first_callback_captures_perm_id(self, tmp_path: Path) -> None:
        """First callback sets perm_id on the audit row."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=0.0,
                    remaining=100.0,
                )
            )
        )

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["perm_id"] == 55555

    def test_partial_fill_updates_quantities(self, tmp_path: Path) -> None:
        """Partial fill: filled_qty and remaining_qty updated."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=50.0,
                    remaining=50.0,
                    avg_fill_price=150.5,
                )
            )
        )

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["filled_qty"] == 50.0
        assert row["remaining_qty"] == 50.0
        assert row["avg_fill_price"] == 150.5

    def test_full_fill_status_filled(self, tmp_path: Path) -> None:
        """Full fill: status becomes FILLED."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                )
            )
        )

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "FILLED"

    def test_cancelled_status(self, tmp_path: Path) -> None:
        """Cancelled callback: status becomes CANCELLED."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Cancelled",
                    filled=0.0,
                    remaining=0.0,
                )
            )
        )

        row = _get_audit_row(tmp_path / "audit.sqlite", 100)
        assert row is not None
        assert row["status"] == "CANCELLED"


# ══════════════════════════════════════════════════════════════════════════════
# Ledger fill processing
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderStatusLedger:
    """Virtual ledger updates from fill callbacks."""

    def test_partial_fill_updates_ledger(self, tmp_path: Path) -> None:
        """Partial fill: ledger position created with fill_delta qty."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=50.0,
                    remaining=50.0,
                    last_fill_price=151.0,
                    action="BUY",
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("50")
        assert pos.side == "LONG"

    def test_full_fill_updates_ledger(self, tmp_path: Path) -> None:
        """Full fill: ledger position fully filled."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                    action="BUY",
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")

    def test_sell_fill_creates_short(self, tmp_path: Path) -> None:
        """SELL fill creates a SHORT position."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100, action="SELL")

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=50.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                    action="SELL",
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("-50")
        assert pos.side == "SHORT"

    def test_rejected_status_no_ledger_mutation(self, tmp_path: Path) -> None:
        """Rejected status: no ledger mutation (filled=0)."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Inactive",
                    filled=0.0,
                    remaining=0.0,
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"

    def test_sequential_partial_fills_accumulate(self, tmp_path: Path) -> None:
        """Two partial fills accumulate correctly in ledger."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        # First partial: 30 filled
        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=30.0,
                    remaining=70.0,
                    last_fill_price=150.0,
                    action="BUY",
                )
            )
        )
        # Second partial: 70 filled total (delta = 40)
        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=70.0,
                    remaining=30.0,
                    last_fill_price=151.0,
                    action="BUY",
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("70")


# ══════════════════════════════════════════════════════════════════════════════
# Idempotent fill detection (EC-5)
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderStatusIdempotent:
    """Duplicate callback detection (EC-5)."""

    def test_duplicate_callback_skipped(self, tmp_path: Path) -> None:
        """Same (perm_id, filled, remaining) twice → second is a no-op."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        event = _make_event(
            order_id=100,
            perm_id=55555,
            status="Filled",
            filled=100.0,
            remaining=0.0,
            last_fill_price=150.0,
        )

        asyncio.run(em.on_order_status(event))
        # Ledger should show 100
        pos1 = em.ledger.get_position("test_strat", "AAPL")
        assert pos1.quantity == Decimal("100")

        # Second call with identical fill state → skipped, no double-counting
        asyncio.run(em.on_order_status(event))
        pos2 = em.ledger.get_position("test_strat", "AAPL")
        assert pos2.quantity == Decimal("100")  # NOT 200


# ══════════════════════════════════════════════════════════════════════════════
# Strategy on_fill callback
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderStatusStrategyCallback:
    """Strategy on_fill() callback."""

    def test_strategy_on_fill_called(self, tmp_path: Path) -> None:
        """Strategy.on_fill() called on fill with event dict."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        mock_strategy = MagicMock()
        em._strategy_registry["test_strat"] = mock_strategy

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                )
            )
        )

        mock_strategy.on_fill.assert_called_once()
        fill_event = mock_strategy.on_fill.call_args[0][0]
        assert fill_event["perm_id"] == 55555
        assert fill_event["symbol"] == "AAPL"

    def test_strategy_on_fill_exception_continues(self, tmp_path: Path) -> None:
        """Strategy.on_fill() raising exception → WARNING logged, processing continues."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        mock_strategy = MagicMock()
        mock_strategy.on_fill.side_effect = ValueError("strategy bug")
        em._strategy_registry["test_strat"] = mock_strategy

        # Should NOT raise — exception caught internally
        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                )
            )
        )

        # Ledger still updated despite strategy exception
        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")

    def test_no_strategy_registered_no_error(self, tmp_path: Path) -> None:
        """No strategy in registry → on_fill not called, no error."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        # No strategy registered — should not raise
        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                )
            )
        )

        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")


# ══════════════════════════════════════════════════════════════════════════════
# Expiry monitor cleanup
# ══════════════════════════════════════════════════════════════════════════════


class TestOrderStatusExpiryCleanup:
    """Expiry monitor cancelled on full fill."""

    def test_expiry_task_cancelled_on_full_fill(self, tmp_path: Path) -> None:
        """Full fill (remaining=0) cancels the expiry monitor task."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        # Simulate an active expiry task
        mock_task = MagicMock()
        em._expiry_tasks[100] = mock_task

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Filled",
                    filled=100.0,
                    remaining=0.0,
                    last_fill_price=150.0,
                )
            )
        )

        mock_task.cancel.assert_called_once()
        assert 100 not in em._expiry_tasks

    def test_partial_fill_does_not_cancel_expiry(self, tmp_path: Path) -> None:
        """Partial fill (remaining > 0) does NOT cancel the expiry task."""
        em = _make_em(tmp_path)
        _insert_submitted_order(tmp_path / "audit.sqlite", order_id=100)

        mock_task = MagicMock()
        em._expiry_tasks[100] = mock_task

        asyncio.run(
            em.on_order_status(
                _make_event(
                    order_id=100,
                    perm_id=55555,
                    status="Submitted",
                    filled=50.0,
                    remaining=50.0,
                    last_fill_price=150.0,
                )
            )
        )

        mock_task.cancel.assert_not_called()
        assert 100 in em._expiry_tasks
