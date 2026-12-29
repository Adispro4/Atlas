# Feature: execution-manager-risk-gate
# Task 11.3: Mocked-boundary integration tests
"""Integration tests for ExecutionManager end-to-end flows.

All tests use a MockGateway — no live TWS connection required.
These tests exercise multi-component flows:
  - Full submit_signal() → 10-gate accept → bracket → audit → mock gateway.
  - Fill callback → ledger update → strategy.on_fill().
  - Emergency liquidation → global cancel + emergency orders.
  - Sequential signal processing (delta from updated position).
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path  # noqa: TC003 — used at runtime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from src.core.config import SystemConfig
from src.core.context import LiveContext
from src.core.contracts import EquityContract
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager
from src.execution.orders.risk import BracketPolicy, RiskGate
from src.gateway.order_ids import OrderIdDispenser
from src.strategy.models import SignalOutput


# ── Shared infrastructure ────────────────────────────────────────────────────


class MockGateway:
    """Records all outbound calls for assertion."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, ...]] = []
        self.cancel_order = AsyncMock()

    async def place_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("place_order", order_id, contract, order))

    async def request_global_cancel(self) -> None:
        self.calls.append(("global_cancel",))

    async def place_emergency_order(self, order_id: int, contract: Any, order: Any) -> None:
        self.calls.append(("emergency_order", order_id, contract, order))

    async def request_emergency_global_cancel(self) -> None:
        self.calls.append(("emergency_global_cancel",))


def _make_em(
    tmp_path: Path,
    *,
    gateway: MockGateway | None = None,
) -> tuple[ExecutionManager, MockGateway]:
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


def _fresh_bar_close() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=5)


def _valid_contract() -> EquityContract:
    return EquityContract(symbol="AAPL", exchange="SMART", currency="USD")


# ══════════════════════════════════════════════════════════════════════════════
# Full submit_signal() → bracket → audit → gateway
# ══════════════════════════════════════════════════════════════════════════════


class TestFullSubmitSignalFlow:
    """End-to-end: signal → gates → bracket → audit → gateway → submitted."""

    def test_bracket_order_end_to_end(self, tmp_path: Path) -> None:
        """Valid BUY signal → 3 bracket orders via mock gateway."""
        em, gw = _make_em(tmp_path)
        signal = SignalOutput(
            signal=1,
            confidence=0.9,
            target_position_size=50.0,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
            )
        )
        assert result.status == "submitted"
        assert result.order_id is not None

        place_calls = [c for c in gw.calls if c[0] == "place_order"]
        assert len(place_calls) == 3

        # Audit DB has 3 SUBMITTED rows
        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        cursor = conn.execute("SELECT COUNT(*) FROM order_audit WHERE status = 'SUBMITTED'")
        assert cursor.fetchone()[0] == 3
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Fill callback → ledger update → strategy.on_fill()
# ══════════════════════════════════════════════════════════════════════════════


class TestFillCallbackFlow:
    """Fill callback → ledger + strategy callback."""

    def test_fill_updates_ledger_and_calls_strategy(self, tmp_path: Path) -> None:
        """Order status fill event updates ledger and calls strategy.on_fill()."""
        em, gw = _make_em(tmp_path)

        # Register a mock strategy
        mock_strategy = MagicMock()
        em._strategy_registry["test_strat"] = mock_strategy

        # Insert a submitted order in the audit DB
        now_iso = datetime.now(UTC).isoformat()
        conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
        conn.execute(
            "INSERT INTO order_audit "
            "(order_id, strategy_name, symbol, action, order_type, "
            "quantity, status, remaining_qty, timeframe, created_at, "
            "submitted_at, last_updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (100, "test_strat", "AAPL", "BUY", "LMT", 50.0, "SUBMITTED", 50.0, "5 mins", now_iso, now_iso, now_iso),
        )
        conn.commit()
        conn.close()

        # Simulate full fill callback
        asyncio.run(
            em.on_order_status(
                {
                    "order_id": 100,
                    "perm_id": 55555,
                    "status": "Filled",
                    "filled": 50.0,
                    "remaining": 0.0,
                    "avg_fill_price": 150.5,
                    "last_fill_price": 150.5,
                    "strategy_name": "test_strat",
                    "symbol": "AAPL",
                    "action": "BUY",
                }
            )
        )

        # Ledger updated
        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("50")
        assert pos.side == "LONG"

        # Strategy callback called
        mock_strategy.on_fill.assert_called_once()


# ══════════════════════════════════════════════════════════════════════════════
# Emergency liquidation → global cancel + emergency orders
# ══════════════════════════════════════════════════════════════════════════════


class TestEmergencyLiquidationFlow:
    """Emergency liquidation end-to-end via mock gateway."""

    def test_liquidation_cancels_and_flattens(self, tmp_path: Path) -> None:
        """Seed positions, call liquidate_all(), verify gateway calls."""
        em, gw = _make_em(tmp_path)

        # Seed positions
        em.ledger.on_fill(
            strategy_name="strat_a",
            symbol="AAPL",
            fill_qty=Decimal("100"),
            fill_price=Decimal("150"),
            perm_id=1,
            timestamp=datetime.now(UTC),
        )
        em.ledger.on_fill(
            strategy_name="strat_b",
            symbol="MSFT",
            fill_qty=Decimal("-50"),
            fill_price=Decimal("300"),
            perm_id=2,
            timestamp=datetime.now(UTC),
        )

        asyncio.run(em.liquidate_all())

        # Global cancel sent
        cancel_calls = [c for c in gw.calls if c[0] == "emergency_global_cancel"]
        assert len(cancel_calls) == 1

        # 2 emergency orders: SELL AAPL + BUY MSFT
        emergency_calls = [c for c in gw.calls if c[0] == "emergency_order"]
        assert len({c[1] for c in emergency_calls}) == 2

        actions = {c[3].action for c in emergency_calls}
        assert "SELL" in actions
        assert "BUY" in actions


# ══════════════════════════════════════════════════════════════════════════════
# Sequential signal processing (EC-6)
# ══════════════════════════════════════════════════════════════════════════════


class TestSequentialSignalProcessing:
    """Two signals for same strategy+symbol: second uses delta from first."""

    def test_second_signal_uses_updated_position(self, tmp_path: Path) -> None:
        """First signal fills, second signal computes delta from updated ledger."""
        em, gw = _make_em(tmp_path)

        # First signal: BUY 100
        signal1 = SignalOutput(
            signal=1,
            confidence=0.9,
            target_position_size=100.0,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        result1 = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal1,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )
        assert result1.status == "submitted"

        # Simulate fill of first order
        asyncio.run(
            em.on_order_status(
                {
                    "order_id": result1.order_id,
                    "perm_id": 55555,
                    "status": "Filled",
                    "filled": 100.0,
                    "remaining": 0.0,
                    "avg_fill_price": 150.0,
                    "last_fill_price": 150.0,
                    "strategy_name": "test_strat",
                    "symbol": "AAPL",
                    "action": "BUY",
                }
            )
        )

        # Verify ledger updated
        pos = em.ledger.get_position("test_strat", "AAPL")
        assert pos.quantity == Decimal("100")

        # Second signal: same target (100) → delta = 0 → no_delta
        signal2 = SignalOutput(
            signal=1,
            confidence=0.9,
            target_position_size=100.0,
            metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
        )
        result2 = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=signal2,
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )
        assert result2.status == "no_delta"
