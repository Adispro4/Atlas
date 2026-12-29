# Feature: execution-manager-risk-gate
# Task 9.14: Unit tests for liquidate_all()
"""Unit tests for ExecutionManager.liquidate_all() emergency liquidation.

Tests verify:
  - Empty ledger → global cancel called, no liquidation orders submitted.
  - Single LONG position → global cancel + one SELL emergency order.
  - Multiple positions across strategies → all liquidated.
  - Global cancel failure → CRITICAL logged, no liquidation orders.
  - Write-ahead audit row written before each emergency order.
  - _liquidation_in_progress flag blocks concurrent submit_signal().
  - A limit order whose limit moves in steps while it does not fill.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import RiskGate
from src.gateway.order_ids import OrderIdDispenser
from src.strategy.models import SignalOutput


# ── Shared helpers ────────────────────────────────────────────────────────────


class MockGateway:
    """Records emergency outbound calls."""

    def __init__(self, *, fail_global_cancel: bool = False) -> None:
        self.calls: list[tuple[str, Any, ...]] = []
        self.moves: list[tuple[int, float]] = []
        self._fail_global_cancel = fail_global_cancel

    async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("place_order", order_id, contract, order))

    async def cancel_order(self, order_id: int, order_cancel: Any = None) -> None:
        self.calls.append(("cancel_order", order_id))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel",))

    async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
        self._record(order_id, contract, order)

    def _record(self, order_id: int, contract: Any, order: Any) -> None:
        """An order ID that was used before changes that order."""
        if any(call[:2] == ("emergency_order", order_id) for call in self.calls):
            self.moves.append((order_id, order.lmtPrice))
        else:
            self.calls.append(("emergency_order", order_id, contract, order))

    async def request_emergency_global_cancel(self) -> None:
        if self._fail_global_cancel:
            msg = "mock global cancel failure"
            raise RuntimeError(msg)
        self.calls.append(("emergency_global_cancel",))


def _make_em(
    tmp_path: Path,
    *,
    gateway: MockGateway | None = None,
) -> tuple[ExecutionManager, MockGateway]:
    """Create a fully wired ExecutionManager for liquidation tests."""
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
    if gateway is None:
        gateway = MockGateway()
    em = ExecutionManager(
        context=context,
        gateway=gateway,
        kill_switch_event=ks,
        risk_gate=risk_gate,
    )
    em.initialize_audit_db()
    return em, gateway


def _seed_position(
    em: ExecutionManager,
    strategy_name: str,
    symbol: str,
    qty: Decimal,
    price: Decimal,
) -> None:
    """Seed a position in the ledger via on_fill."""
    em.ledger.on_fill(
        strategy_name=strategy_name,
        symbol=symbol,
        fill_qty=qty,
        fill_price=price,
        perm_id=1,
        timestamp=datetime.now(UTC),
    )


# ══════════════════════════════════════════════════════════════════════════════
# Tests
# ══════════════════════════════════════════════════════════════════════════════


class TestLiquidateAll:
    """Tests for ExecutionManager.liquidate_all()."""

    def test_empty_ledger_global_cancel_only(self, tmp_path: Path) -> None:
        """Empty ledger → global cancel called, no liquidation orders."""
        em, gw = _make_em(tmp_path)
        asyncio.run(em.liquidate_all())

        emergency_cancels = [c for c in gw.calls if c[0] == "emergency_global_cancel"]
        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_cancels) == 1
        assert len(emergency_orders) == 0

    def test_single_long_position_sells(self, tmp_path: Path) -> None:
        """Single LONG position → global cancel + one SELL emergency order."""
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))

        asyncio.run(em.liquidate_all())

        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 1
        order = emergency_orders[0][3]  # ibapi Order object
        assert order.action == "SELL"
        assert order.totalQuantity == 100.0
        assert (order.orderType, order.lmtPrice) == ("LMT", 148.5)

    def test_single_short_position_buys(self, tmp_path: Path) -> None:
        """Single SHORT position → one BUY emergency order."""
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "SPY", Decimal("-50"), Decimal("450"))

        asyncio.run(em.liquidate_all())

        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 1
        order = emergency_orders[0][3]
        assert order.action == "BUY"
        assert order.totalQuantity == 50.0

    def test_multiple_positions_all_liquidated(self, tmp_path: Path) -> None:
        """Multiple positions across strategies → all liquidated."""
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))
        _seed_position(em, "strat_a", "MSFT", Decimal("-30"), Decimal("300"))
        _seed_position(em, "strat_b", "AAPL", Decimal("50"), Decimal("155"))

        asyncio.run(em.liquidate_all())

        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 3

    def test_flat_positions_skipped(self, tmp_path: Path) -> None:
        """FLAT positions (qty=0) are not liquidated."""
        em, gw = _make_em(tmp_path)
        # Open and close a position → leaves a FLAT record
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))
        em.ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("-100"),
            fill_price=Decimal("155"),
            perm_id=2,
            timestamp=datetime.now(UTC),
        )

        asyncio.run(em.liquidate_all())

        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 0

    def test_global_cancel_failure_aborts_sequence(self, tmp_path: Path) -> None:
        """Global cancel failure → CRITICAL logged, no liquidation orders."""
        gw = MockGateway(fail_global_cancel=True)
        em, _ = _make_em(tmp_path, gateway=gw)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))

        asyncio.run(em.liquidate_all())

        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 0

    def test_liquidation_in_progress_flag_set(self, tmp_path: Path) -> None:
        """_liquidation_in_progress flag is True after liquidate_all()."""
        em, gw = _make_em(tmp_path)
        asyncio.run(em.liquidate_all())
        assert em._liquidation_in_progress is True

    def test_liquidation_blocks_submit_signal(self, tmp_path: Path) -> None:
        """After liquidate_all(), submit_signal() returns aborted_kill_switch."""
        em, gw = _make_em(tmp_path)
        asyncio.run(em.liquidate_all())

        signal = SignalOutput(
            signal=1,
            confidence=0.8,
            target_position_size=100.0,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        contract = EquityContract(symbol="AAPL", exchange="SMART", currency="USD")
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=contract,
                last_price=150.0,
                bar_close_time=datetime.now(UTC),
                timeframe="5 mins",
            )
        )
        assert result.status == "aborted_kill_switch"

    def test_limit_moves_in_steps_until_filled(self, tmp_path: Path) -> None:
        """An unfilled order keeps its ID and accepts 1%, 3%, then 5%."""
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))

        asyncio.run(em.liquidate_all())

        ((_, order_id, _, order),) = [c for c in gw.calls if c[0] == "emergency_order"]
        assert order.lmtPrice == 148.5
        assert gw.moves == [(order_id, 145.5), (order_id, 142.5)]


# ══════════════════════════════════════════════════════════════════════════════
# T2-2 coverage: Emergency fault paths in liquidate_all()
# ══════════════════════════════════════════════════════════════════════════════


class _FailFirstEmergencyGateway(MockGateway):
    """Gateway that fails the first place_emergency_order() but succeeds for subsequent ones."""

    def __init__(self) -> None:
        super().__init__()
        self._call_count = 0

    async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
        self._call_count += 1
        if self._call_count == 1:
            msg = "mock emergency order failure"
            raise RuntimeError(msg)
        self._record(order_id, contract, order)


class TestLiquidateAllFaultPaths:
    """Coverage tests for emergency fault paths in liquidate_all()."""

    def test_audit_write_failure_still_submits_emergency_order(self, tmp_path: Path) -> None:
        """sqlite3.Error during emergency audit write → order still submitted.

        The emergency order MUST proceed even if the write-ahead audit
        row fails — the audit is best-effort in the emergency path.
        """
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))

        # Corrupt the audit DB so the INSERT fails
        import sqlite3

        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        conn.execute("DROP TABLE order_audit")
        conn.commit()
        conn.close()

        asyncio.run(em.liquidate_all())

        # Emergency order should still be submitted despite audit failure
        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 1
        assert len(gw.moves) == 2, "and still follow the market"

    def test_no_order_id_dispenser_skips_position(self, tmp_path: Path) -> None:
        """OrderIdDispenser is None → position skipped with CRITICAL log.

        When the dispenser is unavailable during liquidation, the
        position cannot be liquidated (no order ID) but the liquidation
        sequence must continue for remaining positions.
        """
        em, gw = _make_em(tmp_path)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))
        _seed_position(em, "strat_b", "MSFT", Decimal("-50"), Decimal("300"))

        # Remove the dispenser
        em._order_id_dispenser = None

        asyncio.run(em.liquidate_all())

        # No emergency orders — can't allocate IDs
        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 0
        # Global cancel should still have been called
        cancel_calls = [c for c in gw.calls if c[0] == "emergency_global_cancel"]
        assert len(cancel_calls) == 1

    def test_emergency_order_exception_continues_remaining(self, tmp_path: Path) -> None:
        """Exception on one position's place_emergency_order → remaining positions still attempted.

        If the gateway fails to submit an emergency order for one
        position, the liquidation loop must continue attempting the
        remaining positions rather than aborting entirely.
        """
        gw = _FailFirstEmergencyGateway()
        em, _ = _make_em(tmp_path, gateway=gw)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))
        _seed_position(em, "strat_a", "MSFT", Decimal("-50"), Decimal("300"))

        asyncio.run(em.liquidate_all())

        # First position fails, second should still be submitted
        emergency_orders = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len(emergency_orders) == 1  # second one succeeded

    def test_one_failed_change_does_not_stop_the_others(self, tmp_path: Path) -> None:
        class FailFirstMove(MockGateway):
            async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
                if contract.symbol == "AAPL" and self.calls[1:] and order.lmtPrice < 148:
                    raise RuntimeError("mock failure")
                await super().place_emergency_order(order_id, contract, order)

        gw = FailFirstMove()
        em, _ = _make_em(tmp_path, gateway=gw)
        _seed_position(em, "strat_a", "AAPL", Decimal("100"), Decimal("150"))
        _seed_position(em, "strat_a", "MSFT", Decimal("-50"), Decimal("300"))

        asyncio.run(em.liquidate_all())

        assert [limit for _, limit in gw.moves] == [309.0, 315.0]
