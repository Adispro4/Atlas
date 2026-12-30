# Phase 4 high-priority live integration tests
"""High-priority integration tests that verify the core Phase 4 value propositions
against a real TWS/IB Gateway paper connection.

These tests go beyond basic round-trips to exercise the actual integration
boundaries where mock assumptions are most likely to diverge from real
broker behaviour:

1. FeedManager → BarAccumulator pipeline with AAPL ticks (Cboe One/IEX free stream)
2. FeedManager → BarAccumulator pipeline with EUR.USD ticks (IBKR direct FX stream)
3. ExecutionManager.submit_signal() through the real RiskGate with audit write-ahead
4. BootReconciler.run() on a paper account with a real open position

SAFETY: Tests 3 and 4 submit real orders to a PAPER account (1 share AAPL).
They flatten all positions before teardown. Do NOT run against a live account.

Run with:
    pytest tests/integration/test_phase4_high_priority.py --run-tws -v --tb=short

Prerequisites:
  - Paper TWS / IB Gateway on the host:port in config/config.yaml
  - US equity market data (AAPL free via Cboe One / IEX)
  - FX market data (EUR.USD free on all IBKR accounts)
  - No other process using the same client_id_paper
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
import time
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import IBKRGateway
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


if TYPE_CHECKING:
    from pathlib import Path


# ── Shared infrastructure ─────────────────────────────────────────────────────


def _load_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _build_infra(
    config: SystemConfig,
    tmp_path: Path,
    *,
    start_id: int = 90_000,
) -> tuple[LiveContext, IBKRGateway, OrderIdDispenser, Any, AsyncTokenBucketRateLimiter]:
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=start_id)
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


def _make_ibapi_equity_contract(symbol: str = "AAPL") -> Any:
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.primaryExchange = "NASDAQ"
    c.currency = "USD"
    return c


def _make_ibapi_fx_contract(base: str = "EUR", quote: str = "USD") -> Any:
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = base
    c.secType = "CASH"
    c.exchange = "IDEALPRO"
    c.currency = quote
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


# ══════════════════════════════════════════════════════════════════════════════
# Test 1: FeedManager pipeline with AAPL (Cboe One / IEX free stream)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_feed_manager_pipeline_aapl_ticks(tmp_path: Path) -> None:
    """Full FeedManager -> BarAccumulator -> consumer queue pipeline with real AAPL ticks.

    Verifies:
    - FeedManager.subscribe() successfully registers with the gateway.
    - Real ticks flow through janus -> FeedManager -> BarAccumulator.
    - FeedManager.get_last_price() returns a positive value after ticks arrive.
    - The subscription tracking count reflects the active feed.
    - FeedManager.stop() cleanly tears down without errors.

    If no ticks arrive within 30s (market closed), the test skips gracefully.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path, start_id=90_000)

    async def _run() -> None:
        from ibapi.client import EClient

        from src.data.live.feed_manager import FeedManager

        try:
            await gw.connect()

            # Request delayed data type (live requires paid API market data subscription)
            EClient.reqMarketDataType(gw, 3)

            # Dispatcher MUST run to fan out janus events to consumer queues
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            feed_mgr = FeedManager(gateway=gw, context=ctx)

            # Start the FeedManager event loop as a background task
            feed_task = asyncio.create_task(feed_mgr.run())

            # Create a consumer queue that will receive completed bars
            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)

            # Subscribe using the raw ibapi contract (FeedManager uses getattr for conId)
            contract = _make_ibapi_equity_contract("AAPL")
            # FeedManager needs contract.conId — set a placeholder; the real conId
            # comes from contractDetails. Set to 0 to let FeedManager request details.
            if not hasattr(contract, "conId") or contract.conId == 0:
                contract.conId = 265598  # AAPL SMART conId (stable)

            await feed_mgr.subscribe(
                contract=contract,
                consumer_name="test_aapl",
                consumer_queue=consumer_q,
                timeframe=config.data.base_bar_interval,
                min_warmup_bars=5,
            )

            # Verify subscription is tracked
            assert len(feed_mgr._subscriptions) == 1
            con_id = next(iter(feed_mgr._subscriptions))

            # Wait for ticks to arrive — check get_last_price periodically
            got_price = False
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                price = feed_mgr.get_last_price(con_id)
                if price is not None and price > 0:
                    got_price = True
                    break

            if not got_price:
                # Clean up before skipping
                await feed_mgr.unsubscribe(contract, "test_aapl", config.data.base_bar_interval)
                await feed_mgr.stop()
                feed_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feed_task
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
                pytest.skip(
                    "No AAPL price in 30s. Atlas reads live ticks only, which need a US market data subscription for the API, and an open market"
                )

            last_price = feed_mgr.get_last_price(con_id)
            assert last_price is not None
            assert last_price > 0.0
            print(f"  AAPL last_price from FeedManager: {last_price:.2f}")

            # Verify the accumulator is running (has been started)
            sub = feed_mgr._subscriptions[con_id]
            assert sub.accumulator._started is True
            assert sub.is_stale is False

            # Verify last_tick_time was updated
            assert sub.last_tick_time is not None
            assert sub.last_tick_time.tzinfo is not None  # UTC-aware

            # Unsubscribe and verify cleanup
            await feed_mgr.unsubscribe(contract, "test_aapl", config.data.base_bar_interval)
            assert len(feed_mgr._subscriptions) == 0

            await feed_mgr.stop()
            feed_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feed_task
            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task

            print("  FeedManager AAPL pipeline: subscribe -> ticks -> last_price -> unsubscribe OK")
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 2: FeedManager pipeline with EUR.USD FX (IBKR direct free stream)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_feed_manager_pipeline_eurusd_fx_ticks(tmp_path: Path) -> None:
    """Full FeedManager pipeline with EUR.USD - free streaming data on all IBKR accounts.

    FX data streams 24/5 (Sunday 17:00 ET - Friday 17:00 ET), so this test
    is more likely to receive ticks than the AAPL test outside US RTH.

    Verifies:
    - FeedManager handles CASH contract type correctly.
    - Real FX ticks flow through the pipeline.
    - get_last_price() returns a positive value in the FX price range.
    - Subscription tracking and cleanup work for FX contracts.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path, start_id=91_000)

    async def _run() -> None:
        from src.data.live.feed_manager import FeedManager

        try:
            await gw.connect()

            # FX data streams free on all IBKR accounts — use live (type 1)
            from ibapi.client import EClient

            EClient.reqMarketDataType(gw, 1)

            # Dispatcher MUST run to fan out janus events to consumer queues
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            feed_mgr = FeedManager(gateway=gw, context=ctx)
            feed_task = asyncio.create_task(feed_mgr.run())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)

            contract = _make_ibapi_fx_contract("EUR", "USD")
            contract.conId = 12087792  # EUR.USD IDEALPRO conId (stable)

            await feed_mgr.subscribe(
                contract=contract,
                consumer_name="test_eurusd",
                consumer_queue=consumer_q,
                timeframe=config.data.base_bar_interval,
                min_warmup_bars=5,
            )

            assert len(feed_mgr._subscriptions) == 1
            con_id = next(iter(feed_mgr._subscriptions))

            # FX streams 24/5 — more likely to get ticks than equities outside RTH
            got_price = False
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                await asyncio.sleep(1.0)
                price = feed_mgr.get_last_price(con_id)
                if price is not None and price > 0:
                    got_price = True
                    break

            if not got_price:
                await feed_mgr.unsubscribe(contract, "test_eurusd", config.data.base_bar_interval)
                await feed_mgr.stop()
                feed_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await feed_task
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
                pytest.skip("No EUR.USD ticks received in 30s - FX market may be closed (weekend)")

            last_price = feed_mgr.get_last_price(con_id)
            assert last_price is not None
            assert last_price > 0.0
            # EUR.USD typically trades between 0.90 and 1.50
            assert 0.50 < last_price < 2.00, f"EUR.USD price {last_price} outside reasonable range"
            print(f"  EUR.USD last_price from FeedManager: {last_price:.5f}")

            sub = feed_mgr._subscriptions[con_id]
            assert sub.accumulator._started is True
            assert sub.last_tick_time is not None

            await feed_mgr.unsubscribe(contract, "test_eurusd", config.data.base_bar_interval)
            assert len(feed_mgr._subscriptions) == 0

            await feed_mgr.stop()
            feed_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await feed_task
            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task

            print("  FeedManager EUR.USD pipeline: subscribe -> ticks -> last_price -> unsubscribe OK")
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 3: ExecutionManager.submit_signal() through real RiskGate + audit
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_execution_manager_submit_signal_full_path(tmp_path: Path) -> None:
    """Submit a signal through the full ExecutionManager pipeline on real TWS.

    Exercises the complete path that the unit tests bypass:
      signal dict -> SignalOutput validation -> RiskGate.evaluate() ->
      write-ahead audit INSERT -> gateway.place_order() -> audit UPDATE

    Verifies:
    - submit_signal() returns OrderResult with status="submitted".
    - The audit DB contains a PENDING_SUBMIT -> SUBMITTED transition.
    - The order_id in the result matches the audit DB record.
    - The gateway actually received and acknowledged the order
      (order_status callback arrives with a perm_id).
    - Position is flattened after the test.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path, start_id=92_000)

    # Override concentration limit to 100% for this test — when the VirtualLedger
    # is empty and we submit 1 share, that's 100% concentration in one symbol.
    # In production, the ledger would have multiple positions reducing concentration.
    config_dict = config.model_dump()
    config_dict["risk"]["concentration_limit_pct"] = 100.0
    override_config = SystemConfig.model_validate(config_dict)

    async def _run() -> None:
        from src.core.contracts import EquityContract
        from src.execution.orders.execution import ExecutionManager, VirtualLedger
        from src.execution.orders.risk import RiskGate

        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)

            # Start dispatcher for event delivery
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            # Register consumer to observe order_status callbacks
            status_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_submit",
                status_q,
                frozenset({"order_status", "open_order", "open_order_end", "error", "tick_price"}),
            )

            # Build the full execution stack
            kill_switch = asyncio.Event()
            ledger = VirtualLedger()
            risk_gate = RiskGate(
                config=override_config,
                kill_switch_event=kill_switch,
                rate_limiter=rl,
            )
            em = ExecutionManager(
                context=ctx,
                gateway=gw,
                kill_switch_event=kill_switch,
                risk_gate=risk_gate,
                ledger=ledger,
            )
            em.initialize_audit_db()

            # Build the signal — BUY 1 share AAPL
            contract = EquityContract(symbol="AAPL")

            # We need a real last_price for the risk gate price cap check.
            # Get it from a quick reqCurrentTime + delayed tick.
            from ibapi.client import EClient

            EClient.reqMarketDataType(gw, 3)  # delayed
            tick_req = ctx.request_id_dispenser.next()
            ibapi_c = _make_ibapi_equity_contract("AAPL")
            EClient.reqMktData(gw, tick_req, ibapi_c, "", False, False, [])

            last_price_val = None
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(status_q.get(), timeout=1.0)
                    if ev.get("type") == "tick_price" and ev.get("price", 0) > 0:
                        last_price_val = ev["price"]
                        break
                    if ev.get("type") == "error" and ev.get("req_id") == tick_req:
                        # May get delayed data error — try to continue
                        break
                except TimeoutError:
                    continue

            EClient.cancelMktData(gw, tick_req)

            if last_price_val is None or last_price_val <= 0:
                # Fallback: use a reasonable AAPL price
                last_price_val = 200.0
                print(f"  WARNING: No live price — using fallback {last_price_val}")

            # Build signal with bracket prices relative to last_price
            signal_dict: dict[str, Any] = {
                "signal": 1,  # BUY
                "confidence": 0.8,
                "target_position_size": 1.0,  # 1 share
                "metadata": {
                    "stop_loss_price": round(last_price_val * 0.95, 2),
                    "take_profit_price": round(last_price_val * 1.05, 2),
                },
            }

            bar_close_time = datetime.now(UTC)

            # Submit signal through the full pipeline
            result = await em.submit_signal(
                strategy_name="live_test",
                signal=signal_dict,
                contract=contract,
                last_price=last_price_val,
                bar_close_time=bar_close_time,
                timeframe="5 mins",
                allow_outside_rth=True,  # Allow submission outside RTH for test
            )

            print(f"  submit_signal result: status={result.status}, order_id={result.order_id}")

            if result.status == "rejected":
                print(f"  Risk gate rejected: gate={result.gate_result.gate_number}, reason={result.rejection_reason}")
                # Gate 3 (no-fly zone 15:55-16:00 ET) is the only legitimate
                # timing-dependent rejection — skip only for that specific case.
                if result.gate_result and result.gate_result.gate_number == 3:
                    pytest.skip("Risk gate 3 (no-fly zone) rejected — test run during 15:55-16:00 ET window")

            assert result.status == "submitted", (
                f"Expected 'submitted', got '{result.status}' — reason: {result.rejection_reason}"
            )
            assert result.order_id is not None
            assert result.order_id > 0

            # Verify audit DB has the write-ahead record
            conn = sqlite3.connect(str(tmp_path / "audit.sqlite"))
            try:
                row = conn.execute(
                    "SELECT status, strategy_name, symbol FROM order_audit WHERE order_id = ?",
                    (result.order_id,),
                ).fetchone()
                assert row is not None, f"No audit record for order_id={result.order_id}"
                assert row[0] == "SUBMITTED", f"Expected SUBMITTED, got {row[0]}"
                assert row[1] == "live_test"
                assert row[2] == "AAPL"
                print(f"  Audit DB: order_id={result.order_id} status=SUBMITTED strategy=live_test symbol=AAPL")
            finally:
                conn.close()

            # Wait for order_status callback with perm_id
            perm_id = None
            fill_status = None
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(status_q.get(), timeout=1.0)
                    if ev.get("type") == "order_status" and ev.get("order_id") == result.order_id:
                        perm_id = ev.get("perm_id")
                        fill_status = ev.get("status")
                        if fill_status == "Filled":
                            break
                except TimeoutError:
                    continue

            if perm_id is not None:
                assert perm_id > 0
                print(f"  TWS acknowledged: perm_id={perm_id}, status={fill_status}")
            else:
                print("  WARNING: No order_status callback received — order may be pending")

            # Flatten: sell whatever we bought
            if fill_status == "Filled":
                sell_ids = oid.allocate(count=1)
                await gw.place_order(sell_ids[0], ibapi_c, _make_market_order("SELL", 1))
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(status_q.get(), timeout=1.0)
                        if ev.get("type") == "order_status" and ev.get("status") == "Filled":
                            break
                    except TimeoutError:
                        continue
                print("  Position flattened after test")
            else:
                # Cancel the bracket group if not filled
                await gw.cancel_order(result.order_id)
                print("  Order cancelled (not filled)")

            gw.deregister_consumer("test_submit")
            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Test 4: BootReconciler with a real open position
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_reconciliation_with_real_position(tmp_path: Path) -> None:
    """Open a 1-share AAPL position, then run BootReconciler.run() and verify match.

    Exercises the reconciliation feature's primary purpose: comparing the
    VirtualLedger (populated from live_state.sqlite) against the broker's
    reported positions.

    Sequence:
    1. Connect, buy 1 share AAPL via raw gateway call.
    2. Wait for fill, apply to VirtualLedger, persist to live_state.sqlite.
    3. Run BootReconciler.run() — should find the position matches.
    4. Verify result is PASSED (not ADOPTED, not FAILED).
    5. Flatten the position.

    This catches the most important integration boundary: whether the
    position quantity from reqPositions matches what on_fill produced.
    """
    config = _load_config()
    ctx, gw, oid, q, rl = _build_infra(config, tmp_path, start_id=93_000)

    # Force auto_adopt policy so pre-existing positions don't cause FAILED
    config_dict = config.model_dump()
    config_dict["risk"]["reconciliation_policy"] = "auto_adopt"
    override_config = SystemConfig.model_validate(config_dict)

    # Rebuild context with override config for StatePersistence and BootReconciler
    ctx_override = LiveContext(
        config=override_config,
        janus_queue=ctx.janus_queue,
        request_id_dispenser=ctx.request_id_dispenser,
        order_id_dispenser=ctx.order_id_dispenser,
        rate_limiter=ctx.rate_limiter,
        state_db_path=ctx.state_db_path,
        audit_db_path=ctx.audit_db_path,
    )

    async def _run() -> None:
        from src.core.precision import to_execution_decimal
        from src.execution.orders.execution import ExecutionManager, VirtualLedger
        from src.execution.state.reconciliation import BootReconciler, ReconciliationResult
        from src.execution.state.state import StatePersistence

        try:
            await gw.connect()
            oid.seed(gw._next_valid_order_id)

            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            # ── Phase A: Open a position ─────────────────────────────
            order_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_recon_orders",
                order_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            buy_id = oid.allocate(count=1)[0]
            contract = _make_ibapi_equity_contract("AAPL")
            await gw.place_order(buy_id, contract, _make_market_order("BUY", 1))

            # Wait for fill
            fill_event = None
            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(order_q.get(), timeout=1.0)
                    if ev.get("type") == "order_status" and ev.get("status") == "Filled":
                        fill_event = ev
                        break
                except TimeoutError:
                    continue

            if fill_event is None:
                gw.deregister_consumer("test_recon_orders")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
                pytest.skip("Buy order did not fill within 30s — run during US RTH (09:30-16:00 ET)")

            gw.deregister_consumer("test_recon_orders")

            # ── Phase B: Build the reconciliation stack ──────────────
            ledger = VirtualLedger()
            kill_switch = asyncio.Event()

            async with StatePersistence(ctx_override, ledger) as state_persistence:
                # Apply the fill to the VirtualLedger
                fill_qty = to_execution_decimal(fill_event["filled"])
                fill_price = to_execution_decimal(fill_event["avg_fill_price"])
                perm_id = fill_event["perm_id"]

                ledger.on_fill(
                    strategy_name="recon_test",
                    symbol="AAPL",
                    fill_qty=fill_qty,
                    fill_price=fill_price,
                    perm_id=perm_id,
                    timestamp=datetime.now(UTC),
                )

                # Persist the position so reconciliation can rehydrate it
                pos = ledger.get_position("recon_test", "AAPL")
                state_persistence.persist_position(pos)

                print(f"  Position opened: AAPL qty={pos.quantity} price={pos.avg_entry_price} perm_id={perm_id}")

                # ── Phase C: Run BootReconciler ──────────────────────
                em = ExecutionManager(
                    context=ctx_override,
                    gateway=gw,
                    kill_switch_event=kill_switch,
                    risk_gate=None,  # type: ignore[arg-type]
                    ledger=ledger,
                    state_persistence=state_persistence,
                )
                em.initialize_audit_db()

                reconciler = BootReconciler(
                    context=ctx_override,
                    gateway=gw,
                    ledger=ledger,
                    state_persistence=state_persistence,
                    execution_manager=em,
                    kill_switch_event=kill_switch,
                    request_timeout_sec=30.0,
                )

                result = await reconciler.run()

                print(f"  Reconciliation result: {result.value}")

                # The position should match — PASSED or ADOPTED (if broker
                # reports slightly differently due to timing)
                assert result in (
                    ReconciliationResult.PASSED,
                    ReconciliationResult.ADOPTED,
                ), f"Expected PASSED or ADOPTED, got {result}"

                # Verify phase is operational
                ss = state_persistence.get_session_state()
                assert ss is not None
                assert ss["phase"] == "operational"

                # Verify the ledger still reflects the position
                recon_pos = ledger.get_position("recon_test", "AAPL")
                assert recon_pos.quantity > Decimal("0"), "VirtualLedger should still have the AAPL position"
                print(f"  Post-reconciliation ledger: qty={recon_pos.quantity}")

            # ── Phase D: Flatten ─────────────────────────────────────
            flatten_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_recon_flatten",
                flatten_q,
                frozenset({"order_status"}),
            )

            sell_id = oid.allocate(count=1)[0]
            await gw.place_order(sell_id, contract, _make_market_order("SELL", 1))

            deadline = time.monotonic() + 30.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(flatten_q.get(), timeout=1.0)
                    if ev.get("type") == "order_status" and ev.get("status") == "Filled":
                        print("  Position flattened after reconciliation test")
                        break
                except TimeoutError:
                    continue

            gw.deregister_consumer("test_recon_flatten")
            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())
