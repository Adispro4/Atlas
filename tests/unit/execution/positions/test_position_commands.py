"""Unit tests for ``src.execution.position_commands`` (Feature 9.2, Task 5.4).

Tests cover ``PositionCommandHandler.flatten()`` and ``reduce()`` —
input validation, precondition checks, delegation to
``ExecutionManager.submit_operator_command()``, and result mapping.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / "..."
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from src.execution.orders.execution import OrderResult, VirtualLedger, VirtualPosition
from src.execution.positions.position_commands import CommandResult, PositionCommandHandler


# ── Helpers ──────────────────────────────────────────────────────────────────

_NOW = datetime.now(UTC)
_ZERO = Decimal("0")


def _pos(
    strategy_name: str = "strat_a",
    symbol: str = "AAPL",
    quantity: Decimal = Decimal("100"),
    side: str = "LONG",
    avg_entry_price: Decimal = Decimal("150"),
) -> VirtualPosition:
    """Build a minimal ``VirtualPosition``."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_NOW,
        last_update_time=_NOW,
        perm_id=12345,
        unrealized_pnl=_ZERO,
        realized_pnl=_ZERO,
    )


def _make_handler(
    tmp_path: Path,
    *,
    positions: list[VirtualPosition] | None = None,
    strategy_state: str = "active",
    strategy_exists: bool = True,
    submit_result: OrderResult | None = None,
    with_audit_db: bool = False,
) -> PositionCommandHandler:
    """Build a ``PositionCommandHandler`` with mocked dependencies."""
    ledger = VirtualLedger()
    if positions:
        for p in positions:
            ledger.restore_position(p)

    mock_em: Any = MagicMock()
    if submit_result is None:
        submit_result = OrderResult(status="submitted", order_id=42)
    mock_em.submit_operator_command = AsyncMock(return_value=submit_result)

    mock_sp: Any = MagicMock()
    if strategy_exists:
        mock_sp.get_state.return_value = strategy_state
    else:
        mock_sp.get_state.side_effect = KeyError("not registered")
    mock_sp.write_risk_event = MagicMock()

    audit_db_path: Path | None = None
    if with_audit_db:
        audit_db_path = tmp_path / "audit.sqlite"
        conn = sqlite3.connect(str(audit_db_path))
        conn.execute(
            "CREATE TABLE IF NOT EXISTS order_audit ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "order_id INTEGER NOT NULL, "
            "perm_id INTEGER, "
            "strategy_name TEXT NOT NULL, "
            "symbol TEXT NOT NULL, "
            "action TEXT NOT NULL, "
            "order_type TEXT NOT NULL, "
            "quantity REAL NOT NULL, "
            "status TEXT NOT NULL, "
            "remaining_qty REAL NOT NULL, "
            "timeframe TEXT NOT NULL, "
            "rejection_reason TEXT, "
            "created_at TEXT NOT NULL, "
            "last_updated_at TEXT NOT NULL, "
            "UNIQUE(order_id))"
        )
        conn.commit()
        conn.close()

    return PositionCommandHandler(
        execution_manager=mock_em,
        ledger=ledger,
        state_persistence=mock_sp,
        audit_db_path=audit_db_path,
    )


def _insert_inflight_order(
    audit_db_path: Path,
    strategy_name: str = "strat_a",
    symbol: str = "AAPL",
    status: str = "SUBMITTED",
    rejection_reason: str = "operator_cli_flatten_command",
) -> None:
    """Insert a simulated in-flight order into the audit DB."""
    conn = sqlite3.connect(str(audit_db_path))
    now_iso = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, strategy_name, symbol, action, order_type, quantity, "
        "status, remaining_qty, timeframe, rejection_reason, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (999, strategy_name, symbol, "SELL", "LMT", 100, status, 100, "1 day", rejection_reason, now_iso, now_iso),
    )
    conn.commit()
    conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# flatten() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestFlattenHappyPath:
    """flatten() — strategy exists, non-zero position → submitted."""

    def test_long_position_submitted(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos(side="LONG", quantity=Decimal("100"))])
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "submitted"
        assert result.order_id == 42

    def test_short_position_submitted(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos(side="SHORT", quantity=Decimal("-50"))])
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "submitted"
        assert result.order_id == 42

    def test_delegates_to_submit_operator_command(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos(side="LONG", quantity=Decimal("100"))])
        asyncio.run(handler.flatten("strat_a", "AAPL", source="api"))
        handler._execution_manager.submit_operator_command.assert_called_once_with(
            strategy_name="strat_a",
            symbol="AAPL",
            target_quantity=Decimal("0"),
            current_side="LONG",
            source="api",
        )


class TestFlattenValidation:
    """flatten() — input validation and precondition failures."""

    def test_invalid_symbol_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path)
        result = asyncio.run(handler.flatten("strat_a", "bad symbol!"))
        assert result.status == "rejected"
        assert "invalid_symbol" in (result.reason or "")

    def test_strategy_not_found_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, strategy_exists=False)
        result = asyncio.run(handler.flatten("ghost", "AAPL"))
        assert result.status == "rejected"
        assert result.reason == "strategy_not_found"

    def test_flat_position_no_action(self, tmp_path: Path) -> None:
        """Quantity zero → no_action without submitting an order."""
        handler = _make_handler(tmp_path)  # no positions → default FLAT
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "no_action"
        handler._execution_manager.submit_operator_command.assert_not_called()


class TestFlattenInflight:
    """flatten() — duplicate in-flight detection."""

    def test_inflight_flatten_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            with_audit_db=True,
        )
        _insert_inflight_order(tmp_path / "audit.sqlite")
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "rejected"
        assert result.reason == "flatten_already_in_flight"

    def test_no_inflight_proceeds(self, tmp_path: Path) -> None:
        """No in-flight order → flatten proceeds normally."""
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            with_audit_db=True,
        )
        # DB is empty — no in-flight orders
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "submitted"

    def test_partial_fill_detected_as_inflight(self, tmp_path: Path) -> None:
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            with_audit_db=True,
        )
        _insert_inflight_order(tmp_path / "audit.sqlite", status="PARTIAL_FILL")
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "rejected"
        assert result.reason == "flatten_already_in_flight"

    def test_completed_order_not_detected_as_inflight(self, tmp_path: Path) -> None:
        """A FILLED order should NOT block new flattens."""
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            with_audit_db=True,
        )
        _insert_inflight_order(tmp_path / "audit.sqlite", status="DRY_RUN_FILLED")
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "submitted"


class TestFlattenRiskEvent:
    """flatten() — risk event recording."""

    def test_risk_event_write_failure_proceeds(self, tmp_path: Path) -> None:
        """Risk event write failure → WARNING logged, flatten proceeds."""
        handler = _make_handler(tmp_path, positions=[_pos()])
        handler._state_persistence.write_risk_event.side_effect = RuntimeError("db locked")
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "submitted"


class TestFlattenSubmitFailure:
    """flatten() — submit_operator_command failure propagation."""

    def test_submit_failure_mapped_to_error(self, tmp_path: Path) -> None:
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            submit_result=OrderResult(status="submit_failed", rejection_reason="connection lost"),
        )
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "error"
        assert "connection lost" in (result.reason or "")

    def test_rejected_by_risk_gate(self, tmp_path: Path) -> None:
        handler = _make_handler(
            tmp_path,
            positions=[_pos()],
            submit_result=OrderResult(status="rejected", rejection_reason="kill_switch_active"),
        )
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "rejected"
        assert result.reason == "kill_switch_active"


# ══════════════════════════════════════════════════════════════════════════════
# reduce() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestReduceHappyPath:
    """reduce() — valid partial reduction."""

    def test_reduce_by_partial_quantity(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos(quantity=Decimal("100"))])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 40.0))
        assert result.status == "submitted"
        assert result.order_id == 42
        handler._execution_manager.submit_operator_command.assert_called_once()
        call_kwargs = handler._execution_manager.submit_operator_command.call_args.kwargs
        assert call_kwargs["target_quantity"] == Decimal("60")

    def test_reduce_exact_equals_position_results_in_flat(self, tmp_path: Path) -> None:
        """Reducing by the full quantity → target_quantity=0 (equivalent to flatten)."""
        handler = _make_handler(tmp_path, positions=[_pos(quantity=Decimal("100"))])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 100.0))
        assert result.status == "submitted"
        call_kwargs = handler._execution_manager.submit_operator_command.call_args.kwargs
        assert call_kwargs["target_quantity"] == Decimal("0")


class TestReduceValidation:
    """reduce() — input validation and precondition failures."""

    def test_invalid_symbol_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path)
        result = asyncio.run(handler.reduce("strat_a", "bad!", 10.0))
        assert result.status == "rejected"
        assert "invalid_symbol" in (result.reason or "")

    def test_quantity_zero_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 0.0))
        assert result.status == "rejected"
        assert "invalid_quantity" in (result.reason or "")

    def test_quantity_negative_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", -10.0))
        assert result.status == "rejected"
        assert "invalid_quantity" in (result.reason or "")

    def test_quantity_nan_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", float("nan")))
        assert result.status == "rejected"
        assert "invalid_quantity" in (result.reason or "")

    def test_quantity_inf_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", float("inf")))
        assert result.status == "rejected"
        assert "invalid_quantity" in (result.reason or "")

    def test_quantity_negative_zero_rejected(self, tmp_path: Path) -> None:
        """float('-0.0') passes math.isfinite() but fails quantity > 0 check."""
        handler = _make_handler(tmp_path, positions=[_pos()])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", float("-0.0")))
        assert result.status == "rejected"
        assert "invalid_quantity" in (result.reason or "")

    def test_strategy_not_found_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, strategy_exists=False)
        result = asyncio.run(handler.reduce("ghost", "AAPL", 10.0))
        assert result.status == "rejected"
        assert result.reason == "strategy_not_found"

    def test_strategy_disabled_rejected(self, tmp_path: Path) -> None:
        """Strategy in 'disabled' state → rejected (must be active or paused)."""
        handler = _make_handler(tmp_path, positions=[_pos()], strategy_state="disabled")
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "rejected"
        assert "invalid_state" in (result.reason or "")

    def test_strategy_isolated_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()], strategy_state="isolated")
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "rejected"
        assert "invalid_state" in (result.reason or "")

    def test_flat_position_rejected(self, tmp_path: Path) -> None:
        """No position (FLAT) → rejected."""
        handler = _make_handler(tmp_path)  # no positions
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "rejected"
        assert result.reason == "no_position"

    def test_quantity_exceeds_position_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos(quantity=Decimal("50"))])
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 60.0))
        assert result.status == "rejected"
        assert "exceeds_position" in (result.reason or "")
        assert "60" in (result.reason or "")
        assert "50" in (result.reason or "")


class TestReduceStateConstraints:
    """reduce() — strategy lifecycle state checks."""

    def test_active_state_allowed(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()], strategy_state="active")
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "submitted"

    def test_paused_state_allowed(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()], strategy_state="paused")
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "submitted"

    def test_flattened_state_rejected(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos()], strategy_state="flattened")
        result = asyncio.run(handler.reduce("strat_a", "AAPL", 10.0))
        assert result.status == "rejected"
        assert "invalid_state" in (result.reason or "")


class TestCommandResultMapping:
    """Verify _map_order_result covers all OrderResult status variants."""

    def test_submitted_maps_to_submitted(self) -> None:
        result = PositionCommandHandler._map_order_result(OrderResult(status="submitted", order_id=7))
        assert result == CommandResult(status="submitted", order_id=7)

    def test_rejected_maps_to_rejected(self) -> None:
        result = PositionCommandHandler._map_order_result(
            OrderResult(status="rejected", rejection_reason="kill_switch_active")
        )
        assert result == CommandResult(status="rejected", reason="kill_switch_active")

    def test_validation_error_maps_to_rejected(self) -> None:
        result = PositionCommandHandler._map_order_result(
            OrderResult(status="validation_error", rejection_reason="bad strategy")
        )
        assert result == CommandResult(status="rejected", reason="bad strategy")

    def test_no_action_maps_to_no_action(self) -> None:
        result = PositionCommandHandler._map_order_result(OrderResult(status="no_action"))
        assert result == CommandResult(status="no_action")

    def test_no_delta_maps_to_no_action(self) -> None:
        result = PositionCommandHandler._map_order_result(OrderResult(status="no_delta"))
        assert result == CommandResult(status="no_action")

    def test_submit_failed_maps_to_error(self) -> None:
        result = PositionCommandHandler._map_order_result(
            OrderResult(status="submit_failed", rejection_reason="conn lost")
        )
        assert result == CommandResult(status="error", reason="conn lost")

    def test_aborted_kill_switch_maps_to_error(self) -> None:
        result = PositionCommandHandler._map_order_result(OrderResult(status="aborted_kill_switch"))
        assert result == CommandResult(status="error", reason="aborted_kill_switch")


# ── Property 13 (moved from test_position_monitor_properties.py) ─────────
# Duplicate flatten rejection — in-flight order blocks second flatten


class TestDuplicateFlattenRejection:
    def test_duplicate_flatten_rejected_when_inflight(self, tmp_path: Path) -> None:
        """A second flatten is rejected when an operator flatten order is already in-flight."""
        handler = _make_handler(tmp_path, positions=[_pos()], with_audit_db=True)
        _insert_inflight_order(
            handler._audit_db_path,
            strategy_name="strat_a",
            symbol="AAPL",
            status="SUBMITTED",
            rejection_reason="operator_cli_flatten_command",
        )
        result = asyncio.run(handler.flatten("strat_a", "AAPL"))
        assert result.status == "rejected"
        assert result.reason == "flatten_already_in_flight"


# ── Positions without a strategy ─────────────────────────────────────────


class TestOrphan:
    """``orphan`` has no saved state, and its positions can still be closed and reduced."""

    def _handler(self, tmp_path: Path) -> PositionCommandHandler:
        return _make_handler(tmp_path, positions=[_pos("orphan", "MSFT", Decimal("30"))], strategy_exists=False)

    def test_flatten(self, tmp_path: Path) -> None:
        handler = self._handler(tmp_path)
        result = asyncio.run(handler.flatten("orphan", "MSFT"))
        assert result.status == "submitted"
        call = handler._execution_manager.submit_operator_command.call_args.kwargs
        assert (call["strategy_name"], call["symbol"], call["target_quantity"]) == ("orphan", "MSFT", _ZERO)

    def test_reduce(self, tmp_path: Path) -> None:
        handler = self._handler(tmp_path)
        result = asyncio.run(handler.reduce("orphan", "MSFT", 10.0))
        assert result.status == "submitted"
        call = handler._execution_manager.submit_operator_command.call_args.kwargs
        assert call["target_quantity"] == Decimal("20")

    def test_reduce_by_more_than_it_holds_is_rejected(self, tmp_path: Path) -> None:
        handler = self._handler(tmp_path)
        result = asyncio.run(handler.reduce("orphan", "MSFT", 31.0))
        assert result.status == "rejected"
        handler._execution_manager.submit_operator_command.assert_not_called()

    def test_another_name_without_a_state_is_still_unknown(self, tmp_path: Path) -> None:
        handler = _make_handler(tmp_path, positions=[_pos("ghost", "MSFT", Decimal("30"))], strategy_exists=False)
        assert asyncio.run(handler.flatten("ghost", "MSFT")).reason == "strategy_not_found"
        handler._execution_manager.submit_operator_command.assert_not_called()
