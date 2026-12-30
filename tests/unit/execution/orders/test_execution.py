# Feature: boot-reconciliation
# Task 1.6: Unit tests for ExecutionManager ledger injection (Task 1.5)
"""Unit tests for ExecutionManager constructor ledger injection.

Verifies that ExecutionManager accepts an optional ``ledger`` parameter
and uses the injected instance instead of creating a fresh one.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime: tmp_path / "..."
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.config import ExecutionConfig, ListingConfig, SystemConfig
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger, VirtualPosition
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_context(tmp_path: Path) -> LiveContext:
    """Build a minimal LiveContext for ExecutionManager construction."""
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
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
    )


def _make_em(
    tmp_path: Path,
    *,
    ledger: VirtualLedger | None = None,
) -> ExecutionManager:
    """Create an ExecutionManager with optional ledger injection."""
    context = _make_context(tmp_path)
    ks = asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        ledger=ledger,
    )


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestExecutionManagerLedgerInjection:
    """Verify optional ledger parameter on ExecutionManager.__init__() (Req 13.2)."""

    def test_injected_ledger_used(self, tmp_path: Path) -> None:
        """When ledger is provided, ExecutionManager uses that instance."""
        injected = VirtualLedger()
        em = _make_em(tmp_path, ledger=injected)
        assert em._ledger is injected

    def test_no_ledger_creates_fresh(self, tmp_path: Path) -> None:
        """When ledger is omitted, ExecutionManager creates a new VirtualLedger."""
        em = _make_em(tmp_path)
        assert isinstance(em._ledger, VirtualLedger)

    def test_no_ledger_backward_compatible(self, tmp_path: Path) -> None:
        """Omitting ledger matches the pre-4.6 behaviour (fresh empty ledger)."""
        em = _make_em(tmp_path)
        # Fresh ledger has no positions
        all_pos = em._ledger.get_all_positions()
        assert all_pos == {}

    def test_injected_ledger_state_visible(self, tmp_path: Path) -> None:
        """Positions in the injected ledger are visible to the ExecutionManager."""
        from datetime import UTC, datetime
        from decimal import Decimal

        injected = VirtualLedger()
        injected.on_fill(
            strategy_name="pre_strat",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        em = _make_em(tmp_path, ledger=injected)
        pos = em._ledger.get_position("pre_strat", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"


# ── Feature 5.1: Strategy Dispatcher & Computation Budget ─────────────────────
# Task 1.4: Unit tests for register_strategy() and deregister_strategy()


class TestExecutionManagerStrategyRegistry:
    """Verify register_strategy() and deregister_strategy() encapsulation (Req 12.1, 12.2)."""

    def test_register_adds_entry(self, tmp_path: Path) -> None:
        """register_strategy() stores the instance in _strategy_registry."""
        em = _make_em(tmp_path)
        mock_instance: Any = MagicMock()
        em.register_strategy("my_sma", mock_instance)
        assert em._strategy_registry["my_sma"] is mock_instance

    def test_register_overwrites_existing(self, tmp_path: Path) -> None:
        """Calling register_strategy() twice with the same name overwrites."""
        em = _make_em(tmp_path)
        first: Any = MagicMock()
        second: Any = MagicMock()
        em.register_strategy("my_sma", first)
        em.register_strategy("my_sma", second)
        assert em._strategy_registry["my_sma"] is second

    def test_deregister_removes_entry(self, tmp_path: Path) -> None:
        """deregister_strategy() removes the named entry."""
        em = _make_em(tmp_path)
        mock_instance: Any = MagicMock()
        em.register_strategy("my_sma", mock_instance)
        em.deregister_strategy("my_sma")
        assert "my_sma" not in em._strategy_registry

    def test_deregister_nonexistent_is_noop(self, tmp_path: Path) -> None:
        """deregister_strategy() for an unknown name raises no error."""
        em = _make_em(tmp_path)
        em.deregister_strategy("nonexistent")  # must not raise
        assert "nonexistent" not in em._strategy_registry

    def test_register_logs_info(self, tmp_path: Path, caplog: Any) -> None:
        """register_strategy() emits an INFO log."""
        import logging

        em = _make_em(tmp_path)
        with caplog.at_level(logging.INFO, logger="src.execution.orders.execution"):
            em.register_strategy("my_sma", MagicMock())
        assert any("my_sma" in r.message and "registered" in r.message for r in caplog.records)

    def test_deregister_logs_info(self, tmp_path: Path, caplog: Any) -> None:
        """deregister_strategy() emits an INFO log when removing an entry."""
        import logging

        em = _make_em(tmp_path)
        em.register_strategy("my_sma", MagicMock())
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="src.execution.orders.execution"):
            em.deregister_strategy("my_sma")
        assert any("my_sma" in r.message and "deregistered" in r.message for r in caplog.records)

    def test_deregister_nonexistent_no_log(self, tmp_path: Path, caplog: Any) -> None:
        """deregister_strategy() for unknown name produces no INFO log."""
        import logging

        em = _make_em(tmp_path)
        with caplog.at_level(logging.INFO, logger="src.execution.orders.execution"):
            em.deregister_strategy("ghost")
        deregister_records = [r for r in caplog.records if "deregistered" in r.message]
        assert deregister_records == []


# ══════════════════════════════════════════════════════════════════════════════
# build_emergency_order tests (Feature 5.4, Task 11.3)
# ══════════════════════════════════════════════════════════════════════════════

_ZERO = Decimal("0")


def _ts(minute: int = 0) -> datetime:
    """Create a UTC timestamp for deterministic VirtualPosition construction."""
    return datetime(2024, 6, 15, 14, minute, 0, tzinfo=UTC)


def _make_pos(
    symbol: str = "AAPL",
    sec_type: str = "STK",
    quantity: Decimal = Decimal("100"),
    avg_entry_price: Decimal = Decimal("150"),
    side: str = "LONG",
    strategy_name: str = "test_strat",
) -> VirtualPosition:
    """Create a VirtualPosition for emergency order tests."""
    return VirtualPosition(
        strategy_name=strategy_name,
        symbol=symbol,
        side=side,
        quantity=quantity,
        avg_entry_price=avg_entry_price,
        entry_time=_ts(0),
        last_update_time=_ts(5),
        perm_id=1,
        unrealized_pnl=_ZERO,
        realized_pnl=_ZERO,
        sec_type=sec_type,
    )


class TestBuildEmergencyOrder:
    """Tests for ExecutionManager.build_emergency_order() per-asset collar logic."""

    def test_the_contract_is_the_one_that_was_traded(self, tmp_path: Path) -> None:
        """L4: with the ticker alone, IBKR would not know a London fund, and its position would stay open."""
        em = _make_em(tmp_path)
        listing = ListingConfig(primary_exchange="LSEETF", currency="GBP", market="LONDON")
        execution = ExecutionConfig(listings={"VUAG": listing})
        em._config = SimpleNamespace(execution=execution)  # type: ignore[assignment]
        contract, _order = em.build_emergency_order(_make_pos("VUAG"), "SELL", Decimal(1))
        assert (contract.symbol, contract.currency, contract.primaryExchange) == ("VUAG", "GBP", "LSEETF")
        assert (contract.secType, contract.exchange) == ("STK", "SMART")

    def test_stk_produces_lmt_99pct(self, tmp_path: Path) -> None:
        """STK SELL produces LMT at 1% below reference: IBKR has no MKT PRT for stocks."""
        em = _make_em(tmp_path)
        pos = _make_pos(sec_type="STK", symbol="AAPL", avg_entry_price=Decimal("150"))
        contract, order = em.build_emergency_order(pos, "SELL", Decimal("100"))
        assert (order.orderType, order.lmtPrice) == ("LMT", 148.5)
        assert contract.secType == "STK"
        assert contract.symbol == "AAPL"

    def test_fut_sell_produces_lmt_99pct(self, tmp_path: Path) -> None:
        """FUT SELL produces LMT at 1% below reference (0.99)."""
        em = _make_em(tmp_path)
        pos = _make_pos(sec_type="FUT", symbol="ES", avg_entry_price=Decimal("5000"))
        contract, order = em.build_emergency_order(pos, "SELL", Decimal("2"))
        assert order.orderType == "LMT"
        assert contract.secType == "FUT"
        expected_price = float(Decimal("5000") * Decimal("0.99"))
        assert order.lmtPrice == expected_price

    def test_fut_buy_produces_lmt_101pct(self, tmp_path: Path) -> None:
        """FUT BUY produces LMT at 1% above reference (1.01)."""
        em = _make_em(tmp_path)
        pos = _make_pos(
            sec_type="FUT", symbol="ES", avg_entry_price=Decimal("5000"), side="SHORT", quantity=Decimal("-2")
        )
        contract, order = em.build_emergency_order(pos, "BUY", Decimal("2"))
        assert order.orderType == "LMT"
        expected_price = float(Decimal("5000") * Decimal("1.01"))
        assert order.lmtPrice == expected_price

    def test_opt_sell_produces_lmt_98pct(self, tmp_path: Path) -> None:
        """OPT SELL produces LMT at 2% below reference (0.98)."""
        em = _make_em(tmp_path)
        pos = _make_pos(sec_type="OPT", symbol="AAPL", avg_entry_price=Decimal("5.00"))
        contract, order = em.build_emergency_order(pos, "SELL", Decimal("10"))
        assert order.orderType == "LMT"
        assert contract.secType == "OPT"
        expected_price = float(Decimal("5.00") * Decimal("0.98"))
        assert order.lmtPrice == expected_price

    def test_opt_buy_produces_lmt_102pct(self, tmp_path: Path) -> None:
        """OPT BUY produces LMT at 2% above reference (1.02)."""
        em = _make_em(tmp_path)
        pos = _make_pos(
            sec_type="OPT", symbol="AAPL", avg_entry_price=Decimal("5.00"), side="SHORT", quantity=Decimal("-10")
        )
        contract, order = em.build_emergency_order(pos, "BUY", Decimal("10"))
        assert order.orderType == "LMT"
        expected_price = float(Decimal("5.00") * Decimal("1.02"))
        assert order.lmtPrice == expected_price

    def test_cash_produces_mkt_prt(self, tmp_path: Path) -> None:
        """CASH position produces MKT PRT order."""
        em = _make_em(tmp_path)
        pos = _make_pos(sec_type="CASH", symbol="EUR", avg_entry_price=Decimal("1.0850"))
        contract, order = em.build_emergency_order(pos, "SELL", Decimal("100000"))
        assert order.orderType == "MKT PRT"
        assert contract.secType == "CASH"

    def test_unknown_sec_type_defaults_lmt_1pct(self, tmp_path: Path, caplog: Any) -> None:
        """Unknown sec_type falls back to LMT at 1% collar with WARNING."""
        import logging

        em = _make_em(tmp_path)
        pos = _make_pos(sec_type="BOND", symbol="GOVT", avg_entry_price=Decimal("100"))
        with caplog.at_level(logging.WARNING, logger="src.execution.orders.execution"):
            contract, order = em.build_emergency_order(pos, "SELL", Decimal("50"))
        assert order.orderType == "LMT"
        expected_price = float(Decimal("100") * Decimal("0.99"))
        assert order.lmtPrice == expected_price
        assert any("unrecognized sec_type" in r.message for r in caplog.records)

    def test_all_orders_have_gtc_tif(self, tmp_path: Path) -> None:
        """Every emergency order has tif='GTC'."""
        em = _make_em(tmp_path)
        for sec_type in ("STK", "FUT", "OPT", "CASH"):
            pos = _make_pos(sec_type=sec_type, avg_entry_price=Decimal("100"))
            _, order = em.build_emergency_order(pos, "SELL", Decimal("10"))
            assert order.tif == "GTC", f"tif wrong for {sec_type}"

    def test_all_orders_have_transmit_true(self, tmp_path: Path) -> None:
        """Every emergency order has transmit=True."""
        em = _make_em(tmp_path)
        for sec_type in ("STK", "FUT", "OPT", "CASH"):
            pos = _make_pos(sec_type=sec_type, avg_entry_price=Decimal("100"))
            _, order = em.build_emergency_order(pos, "SELL", Decimal("10"))
            assert order.transmit is True, f"transmit wrong for {sec_type}"

    def test_contract_exchange_and_currency(self, tmp_path: Path) -> None:
        """Every emergency contract has exchange='SMART' and currency='USD'."""
        em = _make_em(tmp_path)
        for sec_type in ("STK", "FUT", "OPT", "CASH"):
            pos = _make_pos(sec_type=sec_type, symbol="TEST")
            contract, _ = em.build_emergency_order(pos, "SELL", Decimal("10"))
            assert contract.exchange == "SMART", f"exchange wrong for {sec_type}"
            assert contract.currency == "USD", f"currency wrong for {sec_type}"


class TestLiquidateAllEnhanced:
    """Tests for liquidate_all() with per-asset emergency order construction."""

    def test_mixed_sec_type_positions(self, tmp_path: Path) -> None:
        """liquidate_all with mixed sec_types submits correct order types per position."""
        from unittest.mock import AsyncMock

        em = _make_em(tmp_path)
        ledger = em._ledger

        # Populate ledger with mixed positions
        ledger.restore_position(
            _make_pos(
                strategy_name="s1",
                symbol="AAPL",
                sec_type="STK",
                quantity=Decimal("100"),
                avg_entry_price=Decimal("150"),
            )
        )
        ledger.restore_position(
            _make_pos(
                strategy_name="s2", symbol="ES", sec_type="FUT", quantity=Decimal("2"), avg_entry_price=Decimal("5000")
            )
        )
        ledger.restore_position(
            _make_pos(
                strategy_name="s3",
                symbol="SPY",
                sec_type="OPT",
                quantity=Decimal("-10"),
                avg_entry_price=Decimal("5"),
                side="SHORT",
            )
        )

        em._gateway.place_emergency_order = AsyncMock()
        em._gateway.request_emergency_global_cancel = AsyncMock()

        asyncio.run(em.liquidate_all())

        # 3 positions → 3 emergency orders
        assert len({call.args[0] for call in em._gateway.place_emergency_order.call_args_list}) == 3

        # Verify each call got a real contract (not None)
        for call in em._gateway.place_emergency_order.call_args_list:
            _order_id, contract, order = call.args
            assert contract is not None
            assert contract.symbol in ("AAPL", "ES", "SPY")
            assert order.tif == "GTC"

    def test_zero_quantity_positions_skipped(self, tmp_path: Path) -> None:
        """Positions with quantity=0 are not liquidated."""
        from unittest.mock import AsyncMock

        em = _make_em(tmp_path)
        ledger = em._ledger

        # One real position, one flat
        ledger.restore_position(_make_pos(strategy_name="s1", symbol="AAPL", quantity=Decimal("100")))
        ledger.restore_position(_make_pos(strategy_name="s2", symbol="MSFT", quantity=_ZERO, side="FLAT"))

        em._gateway.place_emergency_order = AsyncMock()
        em._gateway.request_emergency_global_cancel = AsyncMock()

        asyncio.run(em.liquidate_all())

        # Only 1 order (AAPL), not 2
        assert len({call.args[0] for call in em._gateway.place_emergency_order.call_args_list}) == 1

    def test_audit_row_reflects_actual_order_type(self, tmp_path: Path) -> None:
        """Audit row order_type uses the actual order type (LMT for FUT, not hardcoded MKT PRT)."""
        import sqlite3
        from unittest.mock import AsyncMock

        em = _make_em(tmp_path)
        em.initialize_audit_db()
        ledger = em._ledger

        ledger.restore_position(
            _make_pos(
                strategy_name="s1", symbol="ES", sec_type="FUT", quantity=Decimal("2"), avg_entry_price=Decimal("5000")
            )
        )

        em._gateway.place_emergency_order = AsyncMock()
        em._gateway.request_emergency_global_cancel = AsyncMock()

        asyncio.run(em.liquidate_all())

        # Check audit DB for the order_type
        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        try:
            row = conn.execute("SELECT order_type FROM order_audit LIMIT 1").fetchone()
            assert row is not None
            assert row[0] == "LMT"  # FUT → LMT, not hardcoded MKT PRT
        finally:
            conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Dry Run — Simulated Fill Generator tests (Feature 9.1, Layer 3)
# ══════════════════════════════════════════════════════════════════════════════


def _make_dry_run_context(tmp_path: Path) -> LiveContext:
    """Build a LiveContext with trading_mode='dry_run' for dry run tests."""
    config = SystemConfig(
        ibkr={"trading_mode": "dry_run"},
        storage={
            "live_state_db": str(tmp_path / "dry_state.sqlite"),
            "audit_db": str(tmp_path / "dry_audit.sqlite"),
        },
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
    return LiveContext(
        config=config,
        janus_queue=mock_queue,
        request_id_dispenser=RequestIdDispenser(start_id=1000),
        audit_db_path=tmp_path / "dry_audit.sqlite",
        order_id_dispenser=OrderIdDispenser(db_path=tmp_path / "order_ids.sqlite", start_id=100),
    )


def _make_dry_run_em(
    tmp_path: Path,
    *,
    ledger: VirtualLedger | None = None,
    gateway: Any | None = None,
) -> ExecutionManager:
    """Create an ExecutionManager in dry_run mode with optional overrides."""
    context = _make_dry_run_context(tmp_path)
    ks = asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    if gateway is None:
        gateway = MagicMock()
    return ExecutionManager(
        context=context,
        gateway=gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        ledger=ledger,
    )


def _make_signal(
    *,
    signal: int = 1,
    confidence: float = 0.8,
    target_position_size: float = 100.0,
    stop_loss_price: float = 145.0,
    take_profit_price: float = 160.0,
) -> Any:
    """Build a SignalOutput for test signals."""
    from src.strategy.models import SignalMetadata, SignalOutput

    return SignalOutput(
        signal=signal,
        confidence=confidence,
        target_position_size=target_position_size,
        metadata=SignalMetadata(
            stop_loss_price=stop_loss_price,
            take_profit_price=take_profit_price,
        ),
    )


def _make_equity_contract(symbol: str = "AAPL") -> Any:
    """Build an EquityContract for tests."""
    from src.core.contracts import EquityContract

    return EquityContract(symbol=symbol)


class TestComputeSimulatedFillPrice:
    """Tests for ExecutionManager._compute_simulated_fill_price() (Task 7.2)."""

    def test_buy_with_slippage(self) -> None:
        """BUY with 2bps slippage: 150.00 * 1.0002 = 150.03."""
        result = ExecutionManager._compute_simulated_fill_price(Decimal("150.00"), "BUY", 2)
        expected = Decimal("150.00") * (Decimal("1") + Decimal("2") / Decimal("10000"))
        assert result == expected

    def test_sell_with_slippage(self) -> None:
        """SELL with 2bps slippage: 150.00 * 0.9998 = 149.97."""
        result = ExecutionManager._compute_simulated_fill_price(Decimal("150.00"), "SELL", 2)
        expected = Decimal("150.00") * (Decimal("1") - Decimal("2") / Decimal("10000"))
        assert result == expected

    def test_zero_slippage_returns_base_price(self) -> None:
        """Zero slippage returns the base price unchanged."""
        base = Decimal("200.50")
        for action in ("BUY", "SELL"):
            result = ExecutionManager._compute_simulated_fill_price(base, action, 0)
            assert result == base

    def test_high_slippage_on_low_price_raises(self) -> None:
        """Slippage > 10000bps on SELL → non-positive price → ValueError."""
        with pytest.raises(ValueError, match="non-positive"):
            ExecutionManager._compute_simulated_fill_price(Decimal("0.01"), "SELL", 10001)

    def test_return_type_is_always_decimal(self) -> None:
        """Return value is always Decimal, not float."""
        result = ExecutionManager._compute_simulated_fill_price(Decimal("100"), "BUY", 5)
        assert isinstance(result, Decimal)


class TestSimulateDryRunFill:
    """Tests for ExecutionManager._simulate_dry_run_fill() (Task 7.3)."""

    def test_happy_path_buy(self, tmp_path: Path) -> None:
        """BUY fill updates audit to DRY_RUN_FILLED, ledger increases, on_fill fires."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        # Register a mock strategy for on_fill callback
        mock_strat: Any = MagicMock()
        em.register_strategy("test_sma", mock_strat)

        # Build orders manually to simulate what submit_signal creates
        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 100.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0
        parent_order.tif = "DAY"
        parent_order.transmit = False

        parent_id = 100
        # Insert write-ahead audit row for parent
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "BUY", "LMT", 100.0, "PENDING_SUBMIT", 100.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("100"))

        orders = [(parent_id, MagicMock(), parent_order)]
        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("100"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        assert result.status == "submitted"
        assert result.order_id == parent_id

        # Verify ledger updated
        pos = em._ledger.get_position("test_sma", "AAPL")
        assert pos.quantity == Decimal("100")
        assert pos.side == "LONG"

        # Verify audit row updated
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        row = conn.execute(
            "SELECT status, filled_qty, remaining_qty, perm_id FROM order_audit WHERE order_id = ?",
            (parent_id,),
        ).fetchone()
        conn.close()
        assert row[0] == "DRY_RUN_FILLED"
        assert row[1] == 100.0
        assert row[2] == 0
        assert row[3] == -1  # First synthetic perm_id

        # Verify on_fill callback fired with source='dry_run_simulated'
        mock_strat.on_fill.assert_called_once()
        fill_event = mock_strat.on_fill.call_args[0][0]
        assert fill_event["source"] == "dry_run_simulated"
        assert fill_event["action"] == "BUY"
        assert "timestamp" in fill_event

    def test_sell_path(self, tmp_path: Path) -> None:
        """SELL fill: ledger quantity decreases (negative delta)."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        # Pre-populate a long position
        em._ledger.on_fill(
            strategy_name="test_sma",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=999,
            timestamp=datetime.now(UTC),
        )

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "SELL"
        parent_order.totalQuantity = 100.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 155.0
        parent_order.tif = "DAY"

        parent_id = 101
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "SELL", "LMT", 100.0, "PENDING_SUBMIT", 100.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("100"))
        orders = [(parent_id, MagicMock(), parent_order)]

        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="SELL",
                final_qty=Decimal("100"),
                limit_price=Decimal("155"),
                last_price=Decimal("154"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        assert result.status == "submitted"
        pos = em._ledger.get_position("test_sma", "AAPL")
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"

    def test_bracket_children_cancelled(self, tmp_path: Path) -> None:
        """Bracket children get DRY_RUN_CANCELLED status."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 50.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        tp_order = Order()
        tp_order.action = "SELL"
        tp_order.totalQuantity = 50.0
        tp_order.orderType = "LMT"
        tp_order.lmtPrice = 160.0

        sl_order = Order()
        sl_order.action = "SELL"
        sl_order.totalQuantity = 50.0
        sl_order.orderType = "STP"
        sl_order.auxPrice = 145.0

        parent_id, tp_id, sl_id = 200, 201, 202
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        for oid, action, otype in [(parent_id, "BUY", "LMT"), (tp_id, "SELL", "LMT"), (sl_id, "SELL", "STP")]:
            conn.execute(
                "INSERT INTO order_audit "
                "(order_id, strategy_name, symbol, action, order_type, quantity, "
                "status, remaining_qty, timeframe, created_at, last_updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (oid, "test_sma", "AAPL", action, otype, 50.0, "PENDING_SUBMIT", 50.0, "5 mins", now_iso, now_iso),
            )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("50"))
        orders = [
            (parent_id, MagicMock(), parent_order),
            (tp_id, MagicMock(), tp_order),
            (sl_id, MagicMock(), sl_order),
        ]

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("50"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        parent_row = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()
        tp_row = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (tp_id,)).fetchone()
        sl_row = conn.execute("SELECT status FROM order_audit WHERE order_id = ?", (sl_id,)).fetchone()
        conn.close()

        assert parent_row[0] == "DRY_RUN_FILLED"
        assert tp_row[0] == "DRY_RUN_CANCELLED"
        assert sl_row[0] == "DRY_RUN_CANCELLED"

    def test_exempt_bracket_single_order(self, tmp_path: Path) -> None:
        """Single order (no children) processes correctly without bracket cancellations."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        parent_id = 300
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "BUY", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        assert result.status == "submitted"
        pos = em._ledger.get_position("test_sma", "AAPL")
        assert pos.quantity == Decimal("10")

    def test_synthetic_perm_id_sequence(self, tmp_path: Path) -> None:
        """Synthetic perm_ids are -1, -2, -3 across sequential fills."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))

        async def _run_fills() -> list[int]:
            perm_ids: list[int] = []
            for i in range(3):
                parent_order = Order()
                parent_order.action = "BUY"
                parent_order.totalQuantity = 10.0
                parent_order.orderType = "LMT"
                parent_order.lmtPrice = 150.0

                parent_id = 400 + i
                conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
                now_iso = datetime.now(UTC).isoformat()
                conn.execute(
                    "INSERT INTO order_audit "
                    "(order_id, strategy_name, symbol, action, order_type, quantity, "
                    "status, remaining_qty, timeframe, created_at, last_updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        parent_id,
                        "test_sma",
                        f"SYM{i}",
                        "BUY",
                        "LMT",
                        10.0,
                        "PENDING_SUBMIT",
                        10.0,
                        "5 mins",
                        now_iso,
                        now_iso,
                    ),
                )
                conn.commit()
                conn.close()

                await em._simulate_dry_run_fill(
                    orders=[(parent_id, MagicMock(), parent_order)],
                    parent_id=parent_id,
                    strategy_name="test_sma",
                    symbol=f"SYM{i}",
                    action="BUY",
                    final_qty=Decimal("10"),
                    limit_price=Decimal("150"),
                    last_price=Decimal("151"),
                    gate_result=gate,
                    timeframe="5 mins",
                    sec_type="STK",
                )

                conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
                row = conn.execute("SELECT perm_id FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()
                conn.close()
                perm_ids.append(row[0])
            return perm_ids

        perm_ids = asyncio.run(_run_fills())
        assert perm_ids == [-1, -2, -3]

    def test_stop_order_uses_last_price(self, tmp_path: Path) -> None:
        """STP order type → fill price based on last_price, not limit_price."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "STP"
        parent_order.auxPrice = 155.0

        parent_id = 500
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "BUY", "STP", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("999"),  # Should NOT be used
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        # Verify fill price is based on last_price (151), not limit_price (999)
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        row = conn.execute("SELECT avg_fill_price FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()
        conn.close()
        fill_price = row[0]
        # 151 * 1.0002 = 151.0302 (BUY with 2bps slippage)
        expected = float(Decimal("151") * (Decimal("1") + Decimal("2") / Decimal("10000")))
        assert abs(fill_price - expected) < 0.0001

    def test_market_order_uses_last_price(self, tmp_path: Path) -> None:
        """MKT order type → fill price based on last_price."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "MKT"

        parent_id = 501
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "BUY", "MKT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("999"),
                last_price=Decimal("150"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        row = conn.execute("SELECT avg_fill_price FROM order_audit WHERE order_id = ?", (parent_id,)).fetchone()
        conn.close()
        fill_price = row[0]
        # 150 * 1.0002 = 150.03 (BUY with 2bps)
        expected = float(Decimal("150") * (Decimal("1") + Decimal("2") / Decimal("10000")))
        assert abs(fill_price - expected) < 0.0001

    def test_non_positive_fill_price_rejection(self, tmp_path: Path) -> None:
        """Non-positive simulated fill price → OrderResult(status='rejected'), ledger unchanged."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()
        # Force absurdly high slippage to trigger negative fill price
        em._dry_run_slippage_bps = 20000

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "SELL"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 1.0

        parent_id = 600
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "PENNY", "SELL", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="PENNY",
                action="SELL",
                final_qty=Decimal("10"),
                limit_price=Decimal("1"),
                last_price=Decimal("1"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        assert result.status == "rejected"
        assert result.rejection_reason == "simulated_fill_price_invalid"

        # Ledger should remain unchanged
        pos = em._ledger.get_position("test_sma", "PENNY")
        assert pos.quantity == Decimal("0")
        assert pos.side == "FLAT"

        # Audit should show REJECTED
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        row = conn.execute(
            "SELECT status, rejection_reason FROM order_audit WHERE order_id = ?", (parent_id,)
        ).fetchone()
        conn.close()
        assert row[0] == "REJECTED"
        assert row[1] == "simulated_fill_price_invalid"

    def test_on_fill_exception_does_not_block(self, tmp_path: Path) -> None:
        """Strategy on_fill() raising doesn't prevent OrderResult return."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        mock_strat: Any = MagicMock()
        mock_strat.on_fill.side_effect = RuntimeError("strategy broke")
        em.register_strategy("bad_strat", mock_strat)

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        parent_id = 700
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "bad_strat", "AAPL", "BUY", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        result = asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="bad_strat",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        # Should still succeed despite strategy exception
        assert result.status == "submitted"
        assert result.order_id == parent_id

    def test_expiry_monitor_not_started(self, tmp_path: Path) -> None:
        """Dry run fill does NOT start an expiry monitor task."""
        import sqlite3

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()

        from ibapi.order import Order

        parent_order = Order()
        parent_order.action = "BUY"
        parent_order.totalQuantity = 10.0
        parent_order.orderType = "LMT"
        parent_order.lmtPrice = 150.0

        parent_id = 800
        conn = sqlite3.connect(str(tmp_path / "dry_audit.sqlite"))
        now_iso = datetime.now(UTC).isoformat()
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, quantity, "
            "status, remaining_qty, timeframe, created_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (parent_id, "test_sma", "AAPL", "BUY", "LMT", 10.0, "PENDING_SUBMIT", 10.0, "5 mins", now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        from src.execution.orders.risk import GateResult

        gate = GateResult(outcome="accepted", gate_number=10, final_quantity=Decimal("10"))
        orders = [(parent_id, MagicMock(), parent_order)]

        asyncio.run(
            em._simulate_dry_run_fill(
                orders=orders,
                parent_id=parent_id,
                strategy_name="test_sma",
                symbol="AAPL",
                action="BUY",
                final_qty=Decimal("10"),
                limit_price=Decimal("150"),
                last_price=Decimal("151"),
                gate_result=gate,
                timeframe="5 mins",
                sec_type="STK",
            )
        )

        # No expiry tasks should exist
        assert parent_id not in em._expiry_tasks


class TestSubmitSignalDryRunGate:
    """Verify submit_signal() dry run gate integration (Task 7.4)."""

    def test_dry_run_gateway_never_called(self, tmp_path: Path) -> None:
        """In dry run mode, gateway.place_order() call count is zero."""
        from unittest.mock import AsyncMock

        em = _make_dry_run_em(tmp_path)
        em.initialize_audit_db()
        em._gateway.place_order = AsyncMock()

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_sma",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        assert result.status == "submitted"
        em._gateway.place_order.assert_not_called()

    def test_paper_mode_uses_gateway(self, tmp_path: Path) -> None:
        """In paper mode, gateway.place_order() IS called (existing behavior unchanged)."""
        from unittest.mock import AsyncMock

        # Use regular (paper) _make_em, not dry_run
        em = _make_em(tmp_path)
        em.initialize_audit_db()
        em._gateway.place_order = AsyncMock()

        signal = _make_signal()
        contract = _make_equity_contract()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_sma",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )

        assert result.status == "submitted"
        assert em._gateway.place_order.call_count > 0


# ── Layer 1 Tests (Feature 9.2, Task 3.4) ────────────────────────────────────


def _make_em_with_locks(
    tmp_path: Path,
    *,
    locks: dict[str, asyncio.Event] | None = None,
    ledger: VirtualLedger | None = None,
) -> ExecutionManager:
    """Create an ExecutionManager with optional symbol_adjustment_locks."""
    from unittest.mock import AsyncMock

    context = _make_context(tmp_path)
    ks = asyncio.Event()
    risk_gate = RiskGate(config=context.config, kill_switch_event=ks)
    mock_gateway: Any = MagicMock()
    # Gateway methods that are awaited must be AsyncMock
    mock_gateway.place_order = AsyncMock()
    mock_gateway.cancel_order = AsyncMock()
    mock_gateway.request_global_cancel = AsyncMock()
    mock_gateway.place_emergency_order = AsyncMock()
    mock_gateway.request_emergency_global_cancel = AsyncMock()
    return ExecutionManager(
        context=context,
        gateway=mock_gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
        ledger=ledger,
        symbol_adjustment_locks=locks,
    )


def _build_valid_signal() -> dict:
    """Build a minimal valid signal dict for submit_signal()."""
    return {
        "signal": 1,
        "confidence": 0.9,
        "target_position_size": 100.0,
        "metadata": {
            "stop_loss_price": 90.0,
            "take_profit_price": 110.0,
        },
    }


def _fresh_bar_close() -> datetime:
    """Return a fresh bar close time (now, UTC)."""
    return datetime.now(UTC)


class TestSubmitSignalIsExitOrder:
    """Tests for the ``is_exit_order`` parameter on ``submit_signal()`` (Task 3.1)."""

    def test_closing_a_position_is_an_exit_for_the_risk_gate(self, tmp_path: Path) -> None:
        """The ledger decides, so a caller cannot get an opening order past the gates."""
        from src.core.contracts import EquityContract
        from src.execution.orders.risk import BracketPolicy

        em = _make_em_with_locks(tmp_path)
        em.initialize_audit_db()

        em.ledger.on_fill(
            strategy_name="test_strat",
            symbol="AAPL",
            fill_qty=Decimal("500"),
            fill_price=Decimal("100"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
        signal = _build_valid_signal()

        captured: dict = {}
        original_evaluate = em._risk_gate.evaluate

        def spy_evaluate(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return original_evaluate(**kwargs)

        em._risk_gate.evaluate = spy_evaluate  # type: ignore[method-assign]

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=100.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.MANDATORY,
            )
        )
        assert captured.get("is_exit_order") is True

    def test_only_reduce_never_opens(self, tmp_path: Path) -> None:
        """With is_exit_order=True a target above the position is refused."""
        from src.core.contracts import EquityContract

        em = _make_em_with_locks(tmp_path)
        em.initialize_audit_db()
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_build_valid_signal(),
                contract=EquityContract(symbol="AAPL"),
                last_price=100.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                is_exit_order=True,
            )
        )
        assert (result.status, result.rejection_reason) == ("rejected", "would_increase_position")

    def test_is_exit_order_default_false(self, tmp_path: Path) -> None:
        """Default is_exit_order=False is backward compatible."""
        from src.core.contracts import EquityContract
        from src.execution.orders.risk import BracketPolicy

        em = _make_em_with_locks(tmp_path)
        em.initialize_audit_db()

        contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
        signal = _build_valid_signal()

        captured: dict = {}
        original_evaluate = em._risk_gate.evaluate

        def spy_evaluate(**kwargs: Any) -> Any:
            captured.update(kwargs)
            return original_evaluate(**kwargs)

        em._risk_gate.evaluate = spy_evaluate  # type: ignore[method-assign]

        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=100.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.MANDATORY,
            )
        )
        assert captured.get("is_exit_order") is False


class TestSubmitSignalSymbolLock:
    """Tests for ``_symbol_adjustment_locks`` in ``submit_signal()`` (Task 3.2)."""

    def test_proceeds_when_symbol_not_locked(self, tmp_path: Path) -> None:
        """No lock for the symbol — submit proceeds normally."""
        from src.core.contracts import EquityContract

        locks: dict[str, asyncio.Event] = {}
        em = _make_em_with_locks(tmp_path, locks=locks)
        em.initialize_audit_db()

        contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
        signal = _build_valid_signal()

        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=100.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        assert (
            result.status != "rejected" or result.rejection_reason != "symbol_locked_during_external_close_adjustment"
        )

    def test_proceeds_immediately_when_event_is_set(self, tmp_path: Path) -> None:
        """Lock exists but event is set (unlocked) — no blocking."""
        from src.core.contracts import EquityContract

        async def _run() -> Any:
            evt = asyncio.Event()
            evt.set()
            locks: dict[str, asyncio.Event] = {"AAPL": evt}
            em = _make_em_with_locks(tmp_path, locks=locks)
            em.initialize_audit_db()
            contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
            signal = _build_valid_signal()
            return await em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=100.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )

        result = asyncio.run(_run())
        assert result.rejection_reason != "symbol_locked_during_external_close_adjustment"

    def test_rejects_on_timeout(self, tmp_path: Path) -> None:
        """Lock exists and event never set — times out and returns rejected."""
        from unittest.mock import patch

        from src.core.contracts import EquityContract

        async def _run() -> Any:
            evt = asyncio.Event()  # never set
            locks: dict[str, asyncio.Event] = {"AAPL": evt}
            em = _make_em_with_locks(tmp_path, locks=locks)
            em.initialize_audit_db()
            contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
            signal = _build_valid_signal()

            async def fake_wait_for(coro: Any, *, timeout: float) -> None:
                # Close the coroutine to avoid "coroutine was never awaited" warning
                coro.close()
                raise TimeoutError

            with patch("src.execution.orders.execution.asyncio.wait_for", side_effect=fake_wait_for):
                return await em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=100.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )

        result = asyncio.run(_run())
        assert result.status == "rejected"
        assert result.rejection_reason == "symbol_locked_during_external_close_adjustment"

    def test_blocks_then_proceeds_when_event_set(self, tmp_path: Path) -> None:
        """Lock exists, event not set, then set during wait — proceeds."""
        from src.core.contracts import EquityContract

        async def _run() -> Any:
            evt = asyncio.Event()
            locks: dict[str, asyncio.Event] = {"AAPL": evt}
            em = _make_em_with_locks(tmp_path, locks=locks)
            em.initialize_audit_db()
            contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
            signal = _build_valid_signal()

            async def set_later() -> None:
                await asyncio.sleep(0.05)
                evt.set()

            async with asyncio.TaskGroup() as tg:
                tg.create_task(set_later())
                return await em.submit_signal(
                    strategy_name="test_strat",
                    signal=signal,
                    contract=contract,
                    last_price=100.0,
                    bar_close_time=_fresh_bar_close(),
                    timeframe="5 mins",
                )

        result = asyncio.run(_run())
        assert result.rejection_reason != "symbol_locked_during_external_close_adjustment"

    def test_default_locks_empty_dict(self, tmp_path: Path) -> None:
        """When symbol_adjustment_locks is None, defaults to empty dict."""
        em = _make_em_with_locks(tmp_path, locks=None)
        assert em._symbol_adjustment_locks == {}

    def test_injected_locks_stored(self, tmp_path: Path) -> None:
        """Injected locks dict is the same object (shared reference)."""
        locks: dict[str, asyncio.Event] = {"MSFT": asyncio.Event()}
        em = _make_em_with_locks(tmp_path, locks=locks)
        assert em._symbol_adjustment_locks is locks


class TestSubmitOperatorCommand:
    """Tests for ``ExecutionManager.submit_operator_command()`` (Task 3.3)."""

    def _make_em_with_position(
        self,
        tmp_path: Path,
        strategy_name: str,
        symbol: str,
        quantity: Decimal,
        side: str,
        avg_entry_price: Decimal = Decimal("100"),
    ) -> ExecutionManager:
        """Create an ExecutionManager with a pre-loaded position."""
        ledger = VirtualLedger()
        ledger.restore_position(
            VirtualPosition(
                strategy_name=strategy_name,
                symbol=symbol,
                side=side,
                quantity=quantity,
                avg_entry_price=avg_entry_price,
                entry_time=datetime.now(UTC),
                last_update_time=datetime.now(UTC),
                perm_id=12345,
                unrealized_pnl=Decimal("0"),
                realized_pnl=Decimal("0"),
            )
        )
        em = _make_em_with_locks(tmp_path, ledger=ledger)
        em.initialize_audit_db()
        return em

    def test_flatten_from_long_signal_negative_one(self, tmp_path: Path) -> None:
        """Flatten LONG → signal=-1, target_position_size=0."""
        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("100"), "LONG")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("0"),
                current_side="LONG",
                source="cli",
            )
        )
        sig = captured_kwargs.get("signal")
        assert sig is not None
        assert sig.signal == -1
        assert sig.target_position_size == 0.0

    def test_flatten_from_short_signal_positive_one(self, tmp_path: Path) -> None:
        """Flatten SHORT → signal=1, target_position_size=0."""
        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("-50"), "SHORT")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("0"),
                current_side="SHORT",
            )
        )
        sig = captured_kwargs.get("signal")
        assert sig is not None
        assert sig.signal == 1
        assert sig.target_position_size == 0.0

    def test_reduce_long_residual(self, tmp_path: Path) -> None:
        """Reduce LONG 100→60: signal=1, target_position_size=60."""
        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("100"), "LONG")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("60"),
                current_side="LONG",
            )
        )
        sig = captured_kwargs.get("signal")
        assert sig is not None
        assert sig.signal == 1
        assert sig.target_position_size == 60.0

    def test_reduce_short_residual(self, tmp_path: Path) -> None:
        """Reduce SHORT -50→-30: signal=-1, target_position_size=30."""
        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("-50"), "SHORT")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("30"),
                current_side="SHORT",
            )
        )
        sig = captured_kwargs.get("signal")
        assert sig is not None
        assert sig.signal == -1
        assert sig.target_position_size == 30.0

    def test_uses_bracket_exempt_and_exit_order(self, tmp_path: Path) -> None:
        """submit_operator_command uses BracketPolicy.EXEMPT and is_exit_order=True."""
        from src.execution.orders.risk import BracketPolicy

        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("100"), "LONG")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("0"),
                current_side="LONG",
            )
        )
        assert captured_kwargs.get("bracket_policy") == BracketPolicy.EXEMPT
        assert captured_kwargs.get("is_exit_order") is True

    def test_uses_timeframe_1_day(self, tmp_path: Path) -> None:
        """submit_operator_command always uses timeframe='1 day'."""
        em = self._make_em_with_position(tmp_path, "strat_a", "AAPL", Decimal("100"), "LONG")

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("0"),
                current_side="LONG",
            )
        )
        assert captured_kwargs.get("timeframe") == "1 day"

    def test_placeholder_sl_tp_valid(self, tmp_path: Path) -> None:
        """Placeholder SL/TP must pass SignalOutput's Field(gt=0) validation."""
        em = self._make_em_with_position(
            tmp_path, "strat_a", "AAPL", Decimal("100"), "LONG", avg_entry_price=Decimal("150")
        )

        captured_kwargs: dict = {}
        original_submit = em.submit_signal

        async def spy_submit(**kwargs: Any) -> Any:
            captured_kwargs.update(kwargs)
            return await original_submit(**kwargs)

        em.submit_signal = spy_submit  # type: ignore[method-assign]
        asyncio.run(
            em.submit_operator_command(
                strategy_name="strat_a",
                symbol="AAPL",
                target_quantity=Decimal("0"),
                current_side="LONG",
            )
        )
        sig = captured_kwargs.get("signal")
        assert sig is not None
        assert sig.metadata.stop_loss_price > 0
        assert sig.metadata.take_profit_price > 0
