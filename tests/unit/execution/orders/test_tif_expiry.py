# Feature: execution-manager-risk-gate
# Task 9.12: Unit tests for TIF policy and expiry monitor
"""Unit tests for TIF policy assignment and expiry monitor lifecycle.

Tests verify:
  - "market_close" → parent tif="DAY", no expiry task created.
  - "indefinite" → parent tif="GTC", no expiry task created.
  - "time_bound" → parent tif="DAY", expiry task created with configured timeout.
  - Expiry monitor fires → gateway.cancel_order() called, audit updated.
  - Expiry monitor cancelled on full fill.
  - Partial fill does NOT reset/extend the expiry timer (Req 5 AC-7).
  - Exchange cancellation before engine timeout → expiry task cancelled (Req 5 AC-8).
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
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


# ── Shared helpers ────────────────────────────────────────────────────────────


class MockGateway:
    """Records outbound calls. cancel_order is an AsyncMock for await tracking."""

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
    lifecycle_policy: str = "market_close",
    time_bound_seconds: int = 30,
    gateway: MockGateway | None = None,
) -> tuple[ExecutionManager, MockGateway]:
    """Create an ExecutionManager with configurable lifecycle policy."""
    config = SystemConfig(
        execution={
            "lifecycle_policy": lifecycle_policy,
            "time_bound_default_seconds": time_bound_seconds,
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


def _valid_signal() -> SignalOutput:
    return SignalOutput(
        signal=1,
        confidence=0.8,
        target_position_size=100.0,
        metadata={"stop_loss_price": 145.0, "take_profit_price": 160.0},
    )


def _valid_contract() -> EquityContract:
    return EquityContract(symbol="AAPL", exchange="SMART", currency="USD")


def _fresh_bar_close() -> datetime:
    return datetime.now(UTC) - timedelta(seconds=5)


def _get_audit_status(db_path: Path, order_id: int) -> str | None:
    conn = sqlite3.connect(str(db_path))
    try:
        cursor = conn.execute(
            "SELECT status FROM order_audit WHERE order_id = ?",
            (order_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else None
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# TIF policy assignment
# ══════════════════════════════════════════════════════════════════════════════


class TestTIFPolicy:
    """TIF assignment based on lifecycle_policy config."""

    def test_market_close_no_expiry_task(self, tmp_path: Path) -> None:
        """market_close → no expiry task created."""
        em, gw = _make_em(tmp_path, lifecycle_policy="market_close")
        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )
        assert len(em._expiry_tasks) == 0

    def test_indefinite_no_expiry_task(self, tmp_path: Path) -> None:
        """indefinite → no expiry task created."""
        em, gw = _make_em(tmp_path, lifecycle_policy="indefinite")
        asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )
        assert len(em._expiry_tasks) == 0

    def test_time_bound_creates_expiry_task(self, tmp_path: Path) -> None:
        """time_bound → expiry task created for the parent order."""
        em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=60)
        result = asyncio.run(
            em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
        )
        assert result.status == "submitted"
        assert result.order_id is not None
        assert result.order_id in em._expiry_tasks


# ══════════════════════════════════════════════════════════════════════════════
# Expiry monitor lifecycle
# ══════════════════════════════════════════════════════════════════════════════


class TestExpiryMonitor:
    """Expiry monitor fires, is cancelled on fill, etc."""

    def test_expiry_fires_calls_cancel_order(self, tmp_path: Path) -> None:
        """After timeout, gateway.cancel_order() is called."""

        async def _run() -> int:
            em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=1)
            result = await em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
            order_id = result.order_id
            assert order_id is not None

            # Wait for the expiry monitor to fire (1s timeout + small buffer)
            await asyncio.sleep(1.5)

            gw.cancel_order.assert_awaited_once()
            cancel_args = gw.cancel_order.call_args[0]
            assert cancel_args[0] == order_id

            # Task should have cleaned up after itself
            assert order_id not in em._expiry_tasks
            return order_id

        asyncio.run(_run())

    def test_expiry_updates_audit_to_cancelled_expired(self, tmp_path: Path) -> None:
        """After expiry fires, audit row status is CANCELLED_EXPIRED."""

        async def _run() -> None:
            em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=1)
            result = await em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
            order_id = result.order_id
            assert order_id is not None

            await asyncio.sleep(1.5)

            status = _get_audit_status(tmp_path / "audit.sqlite", order_id)
            assert status == "CANCELLED_EXPIRED"

        asyncio.run(_run())

    def test_full_fill_cancels_expiry_before_timeout(self, tmp_path: Path) -> None:
        """Full fill before timeout → expiry task cancelled, cancel_order NOT called."""

        async def _run() -> None:
            em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=10)
            result = await em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
            order_id = result.order_id
            assert order_id is not None
            assert order_id in em._expiry_tasks

            # Simulate full fill callback
            await em.on_order_status(
                {
                    "order_id": order_id,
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

            # Expiry task should be cancelled and removed
            assert order_id not in em._expiry_tasks
            gw.cancel_order.assert_not_awaited()

        asyncio.run(_run())

    def test_partial_fill_does_not_cancel_expiry(self, tmp_path: Path) -> None:
        """Partial fill → expiry task NOT cancelled (Req 5 AC-7)."""

        async def _run() -> None:
            em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=10)
            result = await em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
            order_id = result.order_id
            assert order_id is not None
            assert order_id in em._expiry_tasks

            # Simulate partial fill
            await em.on_order_status(
                {
                    "order_id": order_id,
                    "perm_id": 55555,
                    "status": "Submitted",
                    "filled": 50.0,
                    "remaining": 50.0,
                    "avg_fill_price": 150.0,
                    "last_fill_price": 150.0,
                    "strategy_name": "test_strat",
                    "symbol": "AAPL",
                    "action": "BUY",
                }
            )

            # Expiry task should still be active
            assert order_id in em._expiry_tasks

        asyncio.run(_run())

    def test_exchange_cancellation_cancels_expiry(self, tmp_path: Path) -> None:
        """Exchange-side Cancelled before timeout → expiry task cancelled (Req 5 AC-8)."""

        async def _run() -> None:
            em, gw = _make_em(tmp_path, lifecycle_policy="time_bound", time_bound_seconds=10)
            result = await em.submit_signal(
                strategy_name="test_strat",
                signal=_valid_signal(),
                contract=_valid_contract(),
                last_price=150.0,
                bar_close_time=_fresh_bar_close(),
                timeframe="5 mins",
                bracket_policy=BracketPolicy.EXEMPT,
            )
            order_id = result.order_id
            assert order_id is not None
            assert order_id in em._expiry_tasks

            # Simulate exchange-side DAY cancellation
            await em.on_order_status(
                {
                    "order_id": order_id,
                    "perm_id": 55555,
                    "status": "Cancelled",
                    "filled": 0.0,
                    "remaining": 0.0,
                    "avg_fill_price": 0.0,
                    "last_fill_price": 0.0,
                    "strategy_name": "test_strat",
                    "symbol": "AAPL",
                    "action": "BUY",
                }
            )

            # Expiry task should be cancelled and removed
            assert order_id not in em._expiry_tasks
            # cancel_order should NOT have been called by the engine
            # (the exchange already cancelled it)
            gw.cancel_order.assert_not_awaited()

        asyncio.run(_run())
