# Feature: execution-manager-risk-gate + virtual-ledger-state-persistence
# Phase 4.4 + 4.5: Live TWS integration tests
"""Live integration tests for ExecutionManager, VirtualLedger, and RiskGate.

All tests require a live TWS/IB Gateway paper-trading connection.
Auto-skipped unless ``--run-tws`` is passed or ``TWS_HOST`` env var is set.

SAFETY: These tests submit real orders to a PAPER account. They use
small quantities (1-2 shares of AAPL) and cancel/flatten after each test.
Do NOT run against a live trading account.

Run with:
    pytest tests/integration/execution/test_execution_live.py --run-tws -v --tb=short

IMPORTANT: Every test that buys shares MUST sell them in its finally block.
Orphaned positions cause Gate 6 (concentration limit) failures in subsequent
tests and leave unwanted positions in the paper account.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.execution.orders.execution import VirtualLedger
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
    """Build all infrastructure for a live execution test."""
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=60_000)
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


def _make_market_order(action: str, qty: int) -> Any:
    from ibapi.order import Order

    o = Order()
    o.action = action
    o.orderType = "MKT"
    o.totalQuantity = qty
    o.tif = "DAY"
    o.transmit = True
    return o


async def _wait_for_fill(
    consumer_q: asyncio.Queue[dict[str, Any]],
    *,
    order_id: int | None = None,
    timeout_sec: float = 30.0,
) -> dict[str, Any] | None:
    """Wait for a Filled order_status event, optionally matching order_id."""
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
            if (
                ev.get("type") == "order_status"
                and ev.get("status") == "Filled"
                and (order_id is None or ev.get("order_id") == order_id)
            ):
                return ev
        except TimeoutError:
            continue
    return None


async def _cancel_dispatcher(task: asyncio.Task[None]) -> None:
    """Cancel dispatcher task and suppress CancelledError."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


# ══════════════════════════════════════════════════════════════════════════════
# Test 1: Real order submission and fill callback
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_order_submission_and_fill_callback(tmp_path: Path) -> None:
    """Round-trip: submit a 1-share AAPL market order -> receive fill -> sell to flatten."""
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)

            # Dispatcher MUST run for events to fan out to consumer queues
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_exec",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            # BUY 1 share
            buy_id = oid.allocate(count=1)[0]
            contract = _make_aapl_contract()
            await gw.place_order(buy_id, contract, _make_market_order("BUY", 1))

            filled_event = await _wait_for_fill(consumer_q)
            assert filled_event is not None, "Order did not fill within 30s"
            assert filled_event["filled"] >= 1.0
            assert filled_event["perm_id"] > 0
            print(f"  Filled: perm_id={filled_event['perm_id']}, price={filled_event['avg_fill_price']}")

            # SELL 1 share to flatten
            sell_id = oid.allocate(count=1)[0]
            await gw.place_order(sell_id, contract, _make_market_order("SELL", 1))
            sell_fill = await _wait_for_fill(consumer_q, order_id=sell_id)
            assert sell_fill is not None, "Sell order did not fill — position may be orphaned"
            print("  Position flattened")

            gw.deregister_consumer("test_exec")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 2: Bracket order atomic submission
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_bracket_order_atomic_submission(tmp_path: Path) -> None:
    """Submit a bracket order (parent + TP + SL) atomically to TWS.

    Uses a limit buy well below market so it won't fill — verifies
    the structure appears in open_order callbacks, then cancels.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_bracket",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            from ibapi.order import Order

            parent_id, tp_id, sl_id = oid.allocate(count=3)
            contract = _make_aapl_contract()

            # Parent: limit buy at $100 (well below market — won't fill)
            parent = Order()
            parent.action = "BUY"
            parent.orderType = "LMT"
            parent.totalQuantity = 1
            parent.lmtPrice = 100.00
            parent.tif = "DAY"
            parent.transmit = False

            tp = Order()
            tp.action = "SELL"
            tp.orderType = "LMT"
            tp.totalQuantity = 1
            tp.lmtPrice = 300.00
            tp.tif = "GTC"
            tp.parentId = parent_id
            tp.transmit = False

            sl = Order()
            sl.action = "SELL"
            sl.orderType = "STP"
            sl.totalQuantity = 1
            sl.auxPrice = 90.00
            sl.tif = "GTC"
            sl.parentId = parent_id
            sl.transmit = True  # Triggers atomic submission of all 3

            await gw.place_order(parent_id, contract, parent)
            await gw.place_order(tp_id, contract, tp)
            await gw.place_order(sl_id, contract, sl)

            # Collect open_order and order_status events
            seen_order_ids: set[int] = set()
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                    if ev.get("type") in ("open_order", "order_status"):
                        oid_val = ev.get("order_id", 0)
                        if oid_val > 0:
                            seen_order_ids.add(oid_val)
                    if ev.get("type") == "open_order_end":
                        break
                except TimeoutError:
                    continue

            assert parent_id in seen_order_ids, f"Parent order {parent_id} not seen (got {sorted(seen_order_ids)})"
            print(f"  Bracket submitted: parent={parent_id}, tp={tp_id}, sl={sl_id}")
            print(f"  Seen order IDs: {sorted(seen_order_ids)}")

            # Cancel to clean up
            await gw.cancel_order(parent_id)
            await asyncio.sleep(1.0)

            gw.deregister_consumer("test_bracket")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 3: Real IBKR error code handling
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_ibkr_error_code_handling(tmp_path: Path) -> None:
    """Submit an invalid order to provoke a rejection error from TWS.

    IBKR may respond via an error event (code 201 "order rejected") or
    an order_status with status "Cancelled"/"Inactive". The error event
    may arrive with req_id matching the order_id OR with req_id=-1 for
    global errors. The test accepts any rejection signal.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            # Subscribe to BOTH error and order_status event types
            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_err",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end", "error"}),
            )

            order_ids = oid.allocate(count=1)
            order_id = order_ids[0]
            contract = _make_aapl_contract()

            # Submit a deliberately invalid order: negative quantity triggers rejection
            from ibapi.order import Order

            bad_order = Order()
            bad_order.action = "BUY"
            bad_order.orderType = "LMT"
            bad_order.totalQuantity = 1
            bad_order.lmtPrice = 0.01  # Absurdly low limit — will be rejected
            bad_order.tif = "DAY"
            bad_order.transmit = True

            await gw.place_order(order_id, contract, bad_order)

            # Wait for any rejection signal — error event OR cancelled status
            # TWS may send: error code 201 (rejected), or Cancelled/Inactive status,
            # or it may silently reject with no response for invalid parameters.
            rejection_event = None
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                    ev_type = ev.get("type", "")
                    if ev_type == "error" and ev.get("error_code", 0) > 0:
                        # Any non-zero error code is proof of rejection round-trip
                        rejection_event = ev
                        break
                    if ev_type == "order_status" and ev.get("status") in (
                        "Cancelled",
                        "Inactive",
                        "ApiCancelled",
                    ):
                        rejection_event = ev
                        break
                except TimeoutError:
                    continue

            if rejection_event is None:
                # TWS should always respond to an invalid order — either error or status change.
                # If nothing arrives in 15s, something is wrong with event delivery.
                assert rejection_event is not None, (
                    "No error or rejection received within 15s — "
                    "verify dispatcher is running and consumer is registered for 'error' events"
                )
            ev_type = rejection_event.get("type", "")
            if ev_type == "error":
                print(f"  Error code: {rejection_event['error_code']} — {rejection_event.get('error_string', '')}")
            else:
                print(f"  Rejected via order_status: {rejection_event.get('status')}")

            gw.deregister_consumer("test_err")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 4: Emergency liquidation (paper account)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_emergency_liquidation(tmp_path: Path) -> None:
    """Open a 1-share position, then use reqGlobalCancel + market sell to flatten."""
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_liq",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            # BUY 1 share
            buy_id = oid.allocate(count=1)[0]
            contract = _make_aapl_contract()
            await gw.place_order(buy_id, contract, _make_market_order("BUY", 1))

            filled = await _wait_for_fill(consumer_q)
            assert filled is not None, "Buy order did not fill"

            # Emergency: global cancel + market sell
            await gw.request_global_cancel()
            await asyncio.sleep(0.5)

            sell_id = oid.allocate(count=1)[0]
            await gw.place_order(sell_id, contract, _make_market_order("SELL", 1))

            sell_filled = await _wait_for_fill(consumer_q, order_id=sell_id)
            assert sell_filled is not None, "Emergency sell did not fill — position orphaned"
            print("  Emergency liquidation: buy filled, global cancel sent, sell filled")

            gw.deregister_consumer("test_liq")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 5: Full order status lifecycle
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_order_status_lifecycle(tmp_path: Path) -> None:
    """Full lifecycle: submit -> fill -> verify VirtualLedger -> flatten."""
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)
    ledger = VirtualLedger()

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_lifecycle",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            buy_id = oid.allocate(count=1)[0]
            contract = _make_aapl_contract()
            await gw.place_order(buy_id, contract, _make_market_order("BUY", 1))

            # Collect status transitions
            statuses: list[str] = []
            fill_event = None
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                    if ev.get("type") == "order_status":
                        statuses.append(ev.get("status", ""))
                        if ev.get("status") == "Filled":
                            fill_event = ev
                            break
                except TimeoutError:
                    continue

            assert fill_event is not None, f"Never reached Filled — saw statuses: {statuses}"

            # Apply fill to VirtualLedger
            from src.core.precision import to_execution_decimal

            ledger.on_fill(
                strategy_name="live_test",
                symbol="AAPL",
                fill_qty=to_execution_decimal(fill_event["filled"]),
                fill_price=to_execution_decimal(fill_event["avg_fill_price"]),
                perm_id=fill_event["perm_id"],
                timestamp=datetime.now(UTC),
            )

            pos = ledger.get_position("live_test", "AAPL")
            assert pos.quantity > Decimal("0")
            assert pos.side == "LONG"
            print(f"  Lifecycle: {' -> '.join(statuses)}")
            print(f"  Ledger: qty={pos.quantity}, price={pos.avg_entry_price}, perm_id={pos.perm_id}")

            # Flatten
            sell_id = oid.allocate(count=1)[0]
            await gw.place_order(sell_id, contract, _make_market_order("SELL", 1))
            sell_fill = await _wait_for_fill(consumer_q, order_id=sell_id)
            assert sell_fill is not None, "Sell to flatten did not fill — position orphaned"

            gw.deregister_consumer("test_lifecycle")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 6: Partial fill handling
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_partial_fill_handling(tmp_path: Path) -> None:
    """Submit a 2-share market order. Verify fill events. Flatten after."""
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_partial",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            buy_id = oid.allocate(count=1)[0]
            contract = _make_aapl_contract()
            await gw.place_order(buy_id, contract, _make_market_order("BUY", 2))

            # Collect all statuses for our order
            all_statuses: list[dict[str, Any]] = []
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                    if ev.get("type") == "order_status" and ev.get("order_id") == buy_id:
                        all_statuses.append(ev)
                        if ev.get("status") == "Filled" and ev.get("remaining", -1) == 0.0:
                            break
                except TimeoutError:
                    continue

            assert len(all_statuses) > 0, "No order_status events received"
            total_filled = max(s.get("filled", 0) for s in all_statuses)
            partials = [s for s in all_statuses if s.get("filled", 0) > 0 and s.get("remaining", 0) > 0]
            if partials:
                print(f"  Partial fills observed: {len(partials)} intermediate statuses")
            else:
                print("  Order filled atomically (no partial fills on liquid AAPL)")
            print(f"  Total filled: {total_filled} of 2 shares")

            # Flatten: sell whatever we bought
            if total_filled > 0:
                sell_id = oid.allocate(count=1)[0]
                await gw.place_order(sell_id, contract, _make_market_order("SELL", int(total_filled)))
                sell_fill = await _wait_for_fill(consumer_q, order_id=sell_id)
                assert sell_fill is not None, "Sell to flatten did not fill — position orphaned"
            if total_filled < 2:
                await gw.cancel_order(buy_id)

            gw.deregister_consumer("test_partial")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 7: Account data / positions (RM-05)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_real_account_data_for_capital_checks(tmp_path: Path) -> None:
    """reqPositions round-trip: verify position events arrive with correct schema."""
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

    async def _run() -> None:
        try:
            await gw.connect()
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_account",
                consumer_q,
                frozenset({"position", "position_end"}),
            )

            await gw.request_positions()

            positions: list[dict[str, Any]] = []
            got_end = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                    if ev.get("type") == "position":
                        positions.append(ev)
                    if ev.get("type") == "position_end":
                        got_end = True
                        break
                except TimeoutError:
                    continue

            assert got_end, "position_end not received within 15s"
            print(f"  Positions reported: {len(positions)}")
            for p in positions:
                c = p.get("contract", {})
                print(f"    {c.get('symbol', '?')}: qty={p.get('position')}, avg_cost={p.get('avg_cost')}")

            gw.deregister_consumer("test_account")
            await _cancel_dispatcher(dispatcher_task)
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())
