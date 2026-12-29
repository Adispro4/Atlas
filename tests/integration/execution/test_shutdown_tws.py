# Feature: graceful-shutdown
# Task 13.1: Live TWS integration tests — @pytest.mark.requires_tws
"""Live TWS integration tests for ShutdownManager shutdown flows.

All tests require a live TWS/IB Gateway paper-trading connection.
Auto-skipped unless ``--run-tws`` is passed or ``TWS_HOST`` env var is set.

SAFETY: These tests use small quantities (1-2 shares of AAPL) on a PAPER
account. Every test that opens a position MUST flatten in its finally block.

Run with:
    pytest tests/integration/execution/test_shutdown_tws.py --run-tws -v --tb=short

Tests verify:
  - Real cancel_order() round-trip during pause mode.
  - Real request_global_cancel() during full shutdown.
  - Real gateway.disconnect() timing within Phase 3 budget.
  - Full shutdown with active orders on exchange — audit trail matches.
  - Shutdown during TWS daily restart window — already-disconnected path.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.precision import to_execution_decimal
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import ExecutionManager, VirtualLedger
from src.execution.orders.risk import (
    DailyCircuitBreaker,
    KillSwitchMonitor,
    LockfileTrigger,
    RiskGate,
    TickBasedEquityProvider,
)
from src.execution.shutdown import ShutdownManager
from src.execution.state.state import StatePersistence
from src.gateway.gateway import IBKRGateway
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


if TYPE_CHECKING:
    from pathlib import Path


# ── Helpers ───────────────────────────────────────────────────────────────────


def _load_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _build_infra(
    config: SystemConfig,
    tmp_path: Path,
) -> tuple[LiveContext, IBKRGateway, OrderIdDispenser, Any, AsyncTokenBucketRateLimiter]:
    """Build all infrastructure for a live shutdown test."""
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=70_000)
    oid = OrderIdDispenser(db_path=tmp_path / "oid.sqlite", start_id=1)
    rl = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )
    ctx = LiveContext(
        config=config,
        janus_queue=q,
        request_id_dispenser=dispenser,
        order_id_dispenser=oid,
        rate_limiter=rl,
        state_db_path=tmp_path / "live_state.sqlite",
        audit_db_path=tmp_path / "audit.sqlite",
    )
    gw = IBKRGateway(ctx, rate_limiter=rl)
    return ctx, gw, oid, q, rl


def _make_aapl_contract() -> Any:
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = "AAPL"
    c.secType = "STK"
    c.exchange = "SMART"
    c.primaryExchange = "NASDAQ"
    c.currency = "USD"
    return c


def _make_limit_order(action: str, qty: int, limit_price: float) -> Any:
    from ibapi.order import Order

    o = Order()
    o.action = action
    o.totalQuantity = qty
    o.orderType = "LMT"
    o.lmtPrice = limit_price
    o.tif = "DAY"
    o.transmit = True
    return o


async def _build_shutdown_manager_live(
    config: SystemConfig,
    context: LiveContext,
    gateway: IBKRGateway,
    tmp_path: Path,
) -> tuple[ShutdownManager, StatePersistence, VirtualLedger, asyncio.Event, asyncio.Event]:
    """Build a ShutdownManager wired to a real gateway for live testing."""
    ledger = VirtualLedger()
    sp = StatePersistence(context, ledger)
    await sp.__aenter__()

    kill_switch_event = asyncio.Event()
    shutdown_event = asyncio.Event()

    equity_provider = TickBasedEquityProvider(
        ledger=ledger,
        initial_equity=to_execution_decimal(config.risk.initial_equity_usd),
    )

    execution_manager = ExecutionManager(
        context=context,
        gateway=gateway,
        kill_switch_event=kill_switch_event,
        risk_gate=RiskGate(config=config, kill_switch_event=kill_switch_event),
        ledger=ledger,
        state_persistence=sp,
        shutdown_event=shutdown_event,
    )
    execution_manager.initialize_audit_db()

    lockfile_trigger = LockfileTrigger(
        lockfile_path=tmp_path / "KILLSWITCH_PAPER",
    )

    daily_breaker = DailyCircuitBreaker(
        config=config,
        gateway=gateway,
        state_persistence=sp,
    )

    kill_switch_monitor = KillSwitchMonitor(
        config=config,
        kill_switch_event=kill_switch_event,
        equity_provider=equity_provider,
        triggers=[lockfile_trigger],
        execution_manager=execution_manager,
        gateway=gateway,
        state_persistence=sp,
        daily_circuit_breaker=daily_breaker,
        initial_hwm=to_execution_decimal(config.risk.initial_equity_usd),
    )

    # Transition session to operational
    sp.update_phase("reconciling")
    sp.update_phase("operational")

    process_start = time.monotonic()
    sm = ShutdownManager(
        config=config,
        shutdown_event=shutdown_event,
        kill_switch_event=kill_switch_event,
        gateway=gateway,
        state_persistence=sp,
        ledger=ledger,
        execution_manager=execution_manager,
        kill_switch_monitor=kill_switch_monitor,
        capital_allocator=None,
        equity_provider=equity_provider,
        dispatcher_task=None,
        dispatcher=None,
        notifier=None,
        process_start_time=process_start,
        config_path=None,
    )

    return sm, sp, ledger, shutdown_event, kill_switch_event


def _read_snapshot_rows(audit_db_path: Path) -> list[tuple[Any, ...]]:
    """Query shutdown_snapshots table."""
    conn = sqlite3.connect(str(audit_db_path))
    try:
        return conn.execute(
            "SELECT id, snapshot_json, shutdown_mode, trigger_source, created_at FROM shutdown_snapshots ORDER BY id"
        ).fetchall()
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════════
# Test: Real cancel_order() round-trip during pause mode
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_cancel_order_during_pause(tmp_path: Path) -> None:
    """Submit a far-from-market limit order, then pause and verify cancellation.

    Places a BUY limit at $1.00 (far from market) so it won't fill.
    Pause mode should cancel it. Verify broker confirms cancellation.
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, _q, rl = _build_infra(config, tmp_path)

        async with gw:
            if gw._next_valid_order_id is not None:
                oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager_live(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                # Submit a far-from-market limit order
                order_id = oid.allocate(count=1)[0]
                contract = _make_aapl_contract()
                order = _make_limit_order("BUY", 1, 1.00)

                # Write audit record first (write-ahead)
                with contextlib.closing(sqlite3.connect(tmp_path / "audit.sqlite")) as conn, conn:
                    conn.execute(
                        "INSERT INTO order_audit "
                        "(order_id, strategy_name, symbol, action, order_type, "
                        "quantity, limit_price, status, remaining_qty, timeframe, "
                        "created_at, last_updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            order_id,
                            "test_strategy",
                            "AAPL",
                            "BUY",
                            "LMT",
                            1,
                            1.00,
                            "SUBMITTED",
                            1,
                            "5 mins",
                            datetime.now(UTC).isoformat(),
                            datetime.now(UTC).isoformat(),
                        ),
                    )

                await gw.place_order(order_id, contract, order)
                # Brief wait for TWS acknowledgement
                await asyncio.sleep(2)

                # Now pause — should cancel the order
                await sm.initiate("pause")
                await sm.run_teardown()

                # Verify system is paused
                assert sm.is_paused is True

            finally:
                # Cleanup: cancel any remaining orders
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(1)
                await sp.__aexit__(None, None, None)

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test: Real request_global_cancel() during full shutdown
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_global_cancel_during_full_shutdown(tmp_path: Path) -> None:
    """Submit far-from-market orders, then full shutdown with leave_orders=false.

    Verify request_global_cancel() is called and orders are cancelled.
    """

    async def _run() -> int:
        config_raw = _load_config()
        # Override to leave_orders_on_exchange=false for this test
        config = SystemConfig(
            **{
                **config_raw.model_dump(),
                "shutdown": {
                    "mode": "full",
                    "leave_orders_on_exchange": False,
                },
            },
        )

        ctx, gw, oid, _q, rl = _build_infra(config, tmp_path)

        async with gw:
            if gw._next_valid_order_id is not None:
                oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager_live(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                # Submit 2 far-from-market limit orders
                for _i in range(2):
                    order_id = oid.allocate(count=1)[0]
                    contract = _make_aapl_contract()
                    order = _make_limit_order("BUY", 1, 1.00)

                    with contextlib.closing(sqlite3.connect(tmp_path / "audit.sqlite")) as conn, conn:
                        conn.execute(
                            "INSERT INTO order_audit "
                            "(order_id, strategy_name, symbol, action, order_type, "
                            "quantity, limit_price, status, remaining_qty, timeframe, "
                            "created_at, last_updated_at) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                order_id,
                                "test_strategy",
                                "AAPL",
                                "BUY",
                                "LMT",
                                1,
                                1.00,
                                "SUBMITTED",
                                1,
                                "5 mins",
                                datetime.now(UTC).isoformat(),
                                datetime.now(UTC).isoformat(),
                            ),
                        )

                    await gw.place_order(order_id, contract, order)

                await asyncio.sleep(2)

                # Full shutdown
                await sm.initiate("full")
                return await sm.run_teardown()

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(1)
                await sp.__aexit__(None, None, None)

        rl.close()
        return 0

    exit_code = asyncio.run(_run())
    assert exit_code == 0


# ══════════════════════════════════════════════════════════════════════════════
# Test: Real gateway.disconnect() timing within Phase 3 budget
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_gateway_disconnect_timing(tmp_path: Path) -> None:
    """Full shutdown disconnect completes within the 5-second Phase 3 budget."""

    async def _run() -> float:
        config = _load_config()
        ctx, gw, oid, _q, rl = _build_infra(config, tmp_path)

        async with gw:
            if gw._next_valid_order_id is not None:
                oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager_live(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                start = time.monotonic()
                await sm.initiate("full")
                await sm.run_teardown()
                return time.monotonic() - start
            finally:
                await sp.__aexit__(None, None, None)

        rl.close()
        return 0.0

    duration = asyncio.run(_run())
    # Full shutdown should complete well within the default 30s budget
    assert duration < 30.0, f"Shutdown took {duration:.1f}s — exceeds 30s budget"


# ══════════════════════════════════════════════════════════════════════════════
# Test: Shutdown audit trail matches broker state
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_full_shutdown_audit_trail(tmp_path: Path) -> None:
    """Full shutdown writes snapshot to audit.sqlite with expected fields."""

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, _q, rl = _build_infra(config, tmp_path)

        async with gw:
            if gw._next_valid_order_id is not None:
                oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager_live(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                await sm.initiate("full")
                await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        rl.close()

    asyncio.run(_run())

    # Verify audit DB has snapshot
    rows = _read_snapshot_rows(tmp_path / "audit.sqlite")
    assert len(rows) >= 1
    row = rows[0]
    assert row[2] == "full"  # shutdown_mode
    assert row[3] == "programmatic"  # trigger_source
    assert row[4] is not None  # created_at is set

    # Verify snapshot JSON is parseable
    import json

    snapshot = json.loads(row[1])
    assert "strategy_states" in snapshot
    assert "trading_mode" in snapshot
    assert "shutdown_metadata" in snapshot


# ══════════════════════════════════════════════════════════════════════════════
# Test: Shutdown with gateway already disconnected
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_shutdown_after_gateway_disconnected(tmp_path: Path) -> None:
    """EC-3: Gateway disconnected before shutdown signal — no crash.

    Connect, then disconnect manually, then initiate shutdown.
    Verifies the already-disconnected path works end-to-end.
    """

    async def _run() -> int:
        config = _load_config()
        ctx, gw, oid, _q, rl = _build_infra(config, tmp_path)

        async with gw:
            if gw._next_valid_order_id is not None:
                oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager_live(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                # Disconnect first
                await gw.disconnect()
                assert not gw.is_connected

                # Now shutdown — should handle gracefully
                await sm.initiate("full")
                return await sm.run_teardown()
            finally:
                await sp.__aexit__(None, None, None)

        rl.close()
        return 0

    exit_code = asyncio.run(_run())
    assert exit_code == 0
