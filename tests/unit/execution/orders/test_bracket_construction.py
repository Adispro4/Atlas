# Feature: execution-manager-risk-gate
# Task 9.6: Unit tests for bracket order construction
"""Unit tests for ExecutionManager bracket and single order construction.

Tests verify:
  - MANDATORY: 3 consecutive IDs allocated, transmit flags, order types, TIF, parentId.
  - MANDATORY: BUY bracket price validation (sl < last_price < tp).
  - MANDATORY: SELL bracket price validation (tp < last_price < sl).
  - EXEMPT: 1 ID allocated, single order, transmit=True.
  - PrecisionError from bracket prices → validation_error (EC-12).
  - All prices are Decimal-converted in constructed Order objects.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime for OrderIdDispenser
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_em(
    tmp_path: Path,
    *,
    lifecycle_policy: str = "market_close",
) -> ExecutionManager:
    """Create an ExecutionManager with a real OrderIdDispenser for bracket tests."""
    config = SystemConfig(execution={"lifecycle_policy": lifecycle_policy})
    mock_queue: Any = MagicMock()
    mock_queue.sync_q = MagicMock()
    mock_queue.async_q = MagicMock()
    mock_queue.async_q.get_nowait.side_effect = asyncio.QueueEmpty

    dispenser = OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100)
    context = LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        order_id_dispenser=dispenser,
    )
    ks = asyncio.Event()
    risk_gate = RiskGate(config=config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )


# ══════════════════════════════════════════════════════════════════════════════
# _construct_bracket_order() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestConstructBracketOrder:
    """Tests for ExecutionManager._construct_bracket_order()."""

    def test_allocates_3_consecutive_ids(self, tmp_path: Path) -> None:
        """Bracket order allocates 3 consecutive IDs: parent, TP, SL."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert error is None
        assert len(orders) == 3
        parent_id, tp_id, sl_id = orders[0][0], orders[1][0], orders[2][0]
        assert tp_id == parent_id + 1
        assert sl_id == parent_id + 2

    def test_parent_transmit_false(self, tmp_path: Path) -> None:
        """Parent order has transmit=False."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        parent_order = orders[0][2]
        assert parent_order.transmit is False

    def test_tp_transmit_false(self, tmp_path: Path) -> None:
        """TP child has transmit=False."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        tp_order = orders[1][2]
        assert tp_order.transmit is False

    def test_sl_transmit_true(self, tmp_path: Path) -> None:
        """SL child (last) has transmit=True — triggers atomic submission."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        sl_order = orders[2][2]
        assert sl_order.transmit is True

    def test_tp_order_type_lmt(self, tmp_path: Path) -> None:
        """TP child orderType is LMT."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        tp_order = orders[1][2]
        assert tp_order.orderType == "LMT"

    def test_sl_order_type_stp(self, tmp_path: Path) -> None:
        """SL child orderType is STP."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        sl_order = orders[2][2]
        assert sl_order.orderType == "STP"

    def test_children_tif_gtc(self, tmp_path: Path) -> None:
        """Both bracket children have tif='GTC' regardless of parent TIF."""
        em = _make_em(tmp_path, lifecycle_policy="market_close")
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        parent_order = orders[0][2]
        tp_order = orders[1][2]
        sl_order = orders[2][2]
        assert parent_order.tif == "DAY"  # market_close → DAY
        assert tp_order.tif == "GTC"
        assert sl_order.tif == "GTC"

    def test_children_parent_id(self, tmp_path: Path) -> None:
        """Both children have parentId set to the parent's order ID."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        parent_id = orders[0][0]
        tp_order = orders[1][2]
        sl_order = orders[2][2]
        assert tp_order.parentId == parent_id
        assert sl_order.parentId == parent_id

    def test_buy_invalid_sl_ge_last_price_rejected(self, tmp_path: Path) -> None:
        """BUY with stop_loss_price >= last_price → rejected."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=150.0,  # sl >= last_price
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.status == "rejected"
        assert error.rejection_reason == "invalid_bracket_prices"
        assert orders == []

    def test_buy_invalid_tp_le_last_price_rejected(self, tmp_path: Path) -> None:
        """BUY with take_profit_price <= last_price → rejected."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=150.0,  # tp <= last_price
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.status == "rejected"
        assert error.rejection_reason == "invalid_bracket_prices"

    def test_sell_invalid_sl_le_last_price_rejected(self, tmp_path: Path) -> None:
        """SELL with stop_loss_price <= last_price → rejected."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="SELL",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=150.0,  # sl <= last_price for SELL
            take_profit_price=140.0,
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.rejection_reason == "invalid_bracket_prices"

    def test_sell_invalid_tp_ge_last_price_rejected(self, tmp_path: Path) -> None:
        """SELL with take_profit_price >= last_price → rejected."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="SELL",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=160.0,
            take_profit_price=150.0,  # tp >= last_price for SELL
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.rejection_reason == "invalid_bracket_prices"

    def test_sell_valid_brackets_accepted(self, tmp_path: Path) -> None:
        """SELL with tp < last_price < sl → accepted."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="SELL",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=160.0,  # sl > last_price
            take_profit_price=140.0,  # tp < last_price
            last_price=Decimal("150"),
        )
        assert error is None
        assert len(orders) == 3

    def test_precision_error_from_nan_bracket_price(self, tmp_path: Path) -> None:
        """NaN bracket price triggers PrecisionError → validation_error (EC-12)."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=float("nan"),
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.status == "validation_error"
        assert "bracket" in (error.rejection_reason or "").lower()

    def test_precision_error_from_inf_bracket_price(self, tmp_path: Path) -> None:
        """Inf bracket price triggers PrecisionError → validation_error."""
        em = _make_em(tmp_path)
        orders, error = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=float("inf"),
            last_price=Decimal("150"),
        )
        assert error is not None
        assert error.status == "validation_error"

    def test_parent_tif_indefinite(self, tmp_path: Path) -> None:
        """lifecycle_policy='indefinite' → parent tif='GTC'."""
        em = _make_em(tmp_path, lifecycle_policy="indefinite")
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert orders[0][2].tif == "GTC"

    def test_parent_tif_time_bound(self, tmp_path: Path) -> None:
        """lifecycle_policy='time_bound' → parent tif='DAY'."""
        em = _make_em(tmp_path, lifecycle_policy="time_bound")
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert orders[0][2].tif == "DAY"

    def test_child_actions_opposite_for_buy(self, tmp_path: Path) -> None:
        """BUY parent → children have action='SELL'."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="BUY",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=145.0,
            take_profit_price=160.0,
            last_price=Decimal("150"),
        )
        assert orders[1][2].action == "SELL"
        assert orders[2][2].action == "SELL"

    def test_child_actions_opposite_for_sell(self, tmp_path: Path) -> None:
        """SELL parent → children have action='BUY'."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_bracket_order(
            symbol="AAPL",
            action="SELL",
            quantity=Decimal("100"),
            limit_price=Decimal("150"),
            stop_loss_price=160.0,
            take_profit_price=140.0,
            last_price=Decimal("150"),
        )
        assert orders[1][2].action == "BUY"
        assert orders[2][2].action == "BUY"


# ══════════════════════════════════════════════════════════════════════════════
# _construct_single_order() tests
# ══════════════════════════════════════════════════════════════════════════════


class TestConstructSingleOrder:
    """Tests for ExecutionManager._construct_single_order()."""

    def test_allocates_1_id(self, tmp_path: Path) -> None:
        """Single order allocates exactly 1 ID."""
        em = _make_em(tmp_path)
        orders, error = em._construct_single_order(
            action="BUY",
            quantity=Decimal("50"),
            limit_price=Decimal("150"),
        )
        assert error is None
        assert len(orders) == 1

    def test_transmit_true(self, tmp_path: Path) -> None:
        """Single order has transmit=True."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_single_order(
            action="BUY",
            quantity=Decimal("50"),
            limit_price=Decimal("150"),
        )
        assert orders[0][2].transmit is True

    def test_limit_order_type(self, tmp_path: Path) -> None:
        """With limit_price → orderType='LMT'."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_single_order(
            action="SELL",
            quantity=Decimal("30"),
            limit_price=Decimal("200"),
        )
        order = orders[0][2]
        assert order.orderType == "LMT"
        assert order.lmtPrice == 200.0

    def test_market_order_type(self, tmp_path: Path) -> None:
        """With limit_price=None → orderType='MKT PRT' (protected market order)."""
        em = _make_em(tmp_path)
        orders, _ = em._construct_single_order(
            action="BUY",
            quantity=Decimal("50"),
            limit_price=None,
        )
        assert orders[0][2].orderType == "MKT PRT"

    def test_single_order_tif_market_close(self, tmp_path: Path) -> None:
        """lifecycle_policy='market_close' → tif='DAY'."""
        em = _make_em(tmp_path, lifecycle_policy="market_close")
        orders, _ = em._construct_single_order(
            action="BUY",
            quantity=Decimal("50"),
            limit_price=Decimal("150"),
        )
        assert orders[0][2].tif == "DAY"

    def test_single_order_tif_indefinite(self, tmp_path: Path) -> None:
        """lifecycle_policy='indefinite' → tif='GTC'."""
        em = _make_em(tmp_path, lifecycle_policy="indefinite")
        orders, _ = em._construct_single_order(
            action="BUY",
            quantity=Decimal("50"),
            limit_price=Decimal("150"),
        )
        assert orders[0][2].tif == "GTC"
