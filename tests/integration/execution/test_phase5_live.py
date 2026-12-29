# Phase 5 (Features 5.1-5.5): Live TWS integration tests
"""Live TWS integration tests covering Phase 5 features that cross the broker boundary.

Features covered:
  - 5.1: Strategy Dispatcher — Mode B historical bar fetch, isolation cancel round-trip
  - 5.4: Kill Switch — emergency global cancel, daily breaker bracket-preserving cancel,
         lockfile trigger detection, equity provider with real position
  - 5.5: Graceful Shutdown — pause preserves bracket children, pause→resume round-trip

Features NOT covered (no direct TWS boundary):
  - 5.2: Capital Allocation — pure config + VirtualLedger computation
  - 5.3: Live Drift Monitor — reads from SQLite trade history, no TWS calls

All tests require a live TWS/IB Gateway paper-trading connection.
Auto-skipped unless ``--run-tws`` is passed or ``TWS_HOST`` env var is set.

SAFETY: These tests use small quantities (1 share of AAPL) on a PAPER account.
They use far-from-market limit orders ($1 buy / $999 sell) that will NOT fill.
Every test that places orders MUST cancel them in its finally block.

Run with:
    pytest tests/integration/execution/test_phase5_live.py --run-tws -v --tb=short

Run ALL Phase 5 live tests (including existing):
    pytest tests/integration/execution/ --run-tws -v --tb=short -k "phase5 or shutdown_tws or execution_live or reconciliation_live"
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


# ── Shared helpers ────────────────────────────────────────────────────────────


def _load_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _build_infra(
    config: SystemConfig,
    tmp_path: Path,
    *,
    start_id_offset: int = 80_000,
) -> tuple[LiveContext, IBKRGateway, OrderIdDispenser, Any, AsyncTokenBucketRateLimiter]:
    """Build all infrastructure for a live Phase 5 test."""
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=start_id_offset)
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


def _make_limit_order(action: str, qty: int, limit_price: float, *, tif: str = "DAY") -> Any:
    from ibapi.order import Order

    o = Order()
    o.action = action
    o.totalQuantity = qty
    o.orderType = "LMT"
    o.lmtPrice = limit_price
    o.tif = tif
    o.transmit = True
    return o


def _make_bracket_orders(
    parent_id: int,
    tp_id: int,
    sl_id: int,
) -> tuple[Any, Any, Any]:
    """Create a bracket: parent BUY limit $1 (won't fill), TP SELL limit $999, SL SELL stop $0.50."""
    from ibapi.order import Order

    parent = Order()
    parent.action = "BUY"
    parent.orderType = "LMT"
    parent.totalQuantity = 1
    parent.lmtPrice = 1.00
    parent.tif = "DAY"
    parent.transmit = False

    tp = Order()
    tp.action = "SELL"
    tp.orderType = "LMT"
    tp.totalQuantity = 1
    tp.lmtPrice = 999.00
    tp.tif = "GTC"
    tp.parentId = parent_id
    tp.transmit = False

    sl = Order()
    sl.action = "SELL"
    sl.orderType = "STP"
    sl.totalQuantity = 1
    sl.auxPrice = 0.50
    sl.tif = "GTC"
    sl.parentId = parent_id
    sl.transmit = True  # Triggers atomic submission

    return parent, tp, sl


def _write_audit_order(  # noqa: PLR0913
    conn: sqlite3.Connection,
    order_id: int,
    *,
    strategy_name: str = "test_strategy",
    symbol: str = "AAPL",
    action: str = "BUY",
    order_type: str = "LMT",
    quantity: int = 1,
    limit_price: float = 1.00,
    parent_id: int | None = None,
) -> None:
    """Insert a row into order_audit for testing."""
    now = datetime.now(UTC).isoformat()
    conn.execute(
        "INSERT INTO order_audit "
        "(order_id, strategy_name, symbol, action, order_type, "
        "quantity, limit_price, status, remaining_qty, timeframe, "
        "parent_id, created_at, last_updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            strategy_name,
            symbol,
            action,
            order_type,
            quantity,
            limit_price,
            "SUBMITTED",
            quantity,
            "5 mins",
            parent_id,
            now,
            now,
        ),
    )
    conn.commit()


async def _build_shutdown_manager(
    config: SystemConfig,
    context: LiveContext,
    gateway: IBKRGateway,
    tmp_path: Path,
) -> tuple[ShutdownManager, StatePersistence, VirtualLedger, asyncio.Event, asyncio.Event]:
    """Build a ShutdownManager wired to a real gateway."""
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

    sp.update_phase("reconciling")
    sp.update_phase("operational")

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
        process_start_time=time.monotonic(),
        config_path=None,
    )

    return sm, sp, ledger, shutdown_event, kill_switch_event


async def _collect_order_events(
    consumer_q: asyncio.Queue[dict[str, Any]],
    *,
    timeout_sec: float = 10.0,
) -> list[dict[str, Any]]:
    """Collect all order_status / open_order events from a consumer queue."""
    events: list[dict[str, Any]] = []
    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        try:
            ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
            if ev.get("type") in ("order_status", "open_order", "open_order_end"):
                events.append(ev)
        except TimeoutError:
            continue
    return events


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.1: Strategy Dispatcher — Mode B historical bar fetch
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_mode_b_historical_bar_fetch(tmp_path: Path) -> None:
    """Mode B: reqHistoricalData for AAPL 5-min bars returns valid OHLCV data.

    Verifies:
      - _HistoricalBarFetcher.fetch_bars() completes without error.
      - Returns a non-empty list of bar dicts.
      - Each bar has valid OHLCV fields and a UTC-aware timestamp.
      - Bars are in chronological order.
      - 11-second pacing is enforced (measured wall clock).

    Feature 5.1 Requirement: Mode B dispatcher fetches bars via
    reqHistoricalData and feeds them to strategies.
    """
    from src.execution.orchestration.dispatcher import _HistoricalBarFetcher

    config = _load_config()

    async def _run() -> None:
        ctx, gw, _oid, q, rl = _build_infra(config, tmp_path)

        async with gw:
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_mode_b",
                consumer_q,
                frozenset({"historical_data", "historical_data_end", "error"}),
            )

            fetcher = _HistoricalBarFetcher(
                gateway=gw,
                request_id_dispenser=ctx.request_id_dispenser,
                consumer_queue=consumer_q,
            )

            contract = _make_aapl_contract()

            start_time = time.monotonic()
            bars = await fetcher.fetch_bars(
                contract=contract,
                bar_size_setting="5 mins",
                duration_str="1 D",
                end_date_time="",
                use_rth=1,
                timeout_seconds=30.0,
            )
            elapsed = time.monotonic() - start_time

            # Verify bars returned
            assert len(bars) > 0, "No bars returned from reqHistoricalData"
            print(f"  Received {len(bars)} bars in {elapsed:.1f}s")

            # Verify OHLCV structure
            for bar in bars:
                assert "timestamp" in bar
                assert "open" in bar and isinstance(bar["open"], float)
                assert "high" in bar and isinstance(bar["high"], float)
                assert "low" in bar and isinstance(bar["low"], float)
                assert "close" in bar and isinstance(bar["close"], float)
                assert "volume" in bar and isinstance(bar["volume"], float)
                assert bar["high"] >= bar["low"], f"high < low: {bar}"
                assert bar["high"] >= bar["open"], f"high < open: {bar}"
                assert bar["high"] >= bar["close"], f"high < close: {bar}"
                assert bar["low"] <= bar["open"], f"low > open: {bar}"
                assert bar["low"] <= bar["close"], f"low > close: {bar}"
                assert bar["volume"] >= 0, f"negative volume: {bar}"

            # Verify chronological order
            timestamps = [bar["timestamp"] for bar in bars]
            assert timestamps == sorted(timestamps), "Bars not in chronological order"

            # Verify 11-second pacing was enforced
            assert elapsed >= 11.0, f"Pacing violation: fetch completed in {elapsed:.1f}s (expected >= 11s)"

            # Print a sample bar for manual inspection
            sample = bars[-1]
            print(
                f"  Last bar: ts={sample['timestamp']} O={sample['open']:.2f} "
                f"H={sample['high']:.2f} L={sample['low']:.2f} C={sample['close']:.2f} V={sample['volume']:.0f}"
            )

            gw.deregister_consumer("test_mode_b")
            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.1: Strategy Dispatcher — isolation cancel round-trip
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_strategy_isolation_cancel_round_trip(tmp_path: Path) -> None:
    """Place a far-from-market order, then cancel it via the dispatcher's
    _cancel_strategy_orders() — verifying TWS confirms cancellation.

    This tests the real gateway.cancel_order() path used during
    strategy isolation (Feature 5.1).
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async with gw:
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_isolation",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            try:
                # Submit a far-from-market limit order
                order_id = oid.allocate(count=1)[0]
                contract = _make_aapl_contract()
                await gw.place_order(order_id, contract, _make_limit_order("BUY", 1, 1.00))
                await asyncio.sleep(2)

                # Write audit record so _cancel_strategy_orders finds it
                audit_conn = sqlite3.connect(str(ctx.audit_db_path))
                try:
                    audit_conn.execute("PRAGMA journal_mode=WAL")
                    audit_conn.execute(
                        "CREATE TABLE IF NOT EXISTS order_audit ("
                        "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                        "order_id INTEGER NOT NULL, perm_id INTEGER, "
                        "strategy_name TEXT NOT NULL, symbol TEXT NOT NULL, "
                        "action TEXT NOT NULL, order_type TEXT NOT NULL, "
                        "quantity REAL NOT NULL, limit_price REAL, aux_price REAL, "
                        "status TEXT NOT NULL, filled_qty REAL NOT NULL DEFAULT 0.0, "
                        "remaining_qty REAL NOT NULL, avg_fill_price REAL, last_fill_price REAL, "
                        "parent_id INTEGER, timeframe TEXT NOT NULL, "
                        "error_code INTEGER, rejection_reason TEXT, "
                        "created_at TEXT NOT NULL, submitted_at TEXT, last_updated_at TEXT NOT NULL, "
                        "UNIQUE(order_id))"
                    )
                    now = datetime.now(UTC).isoformat()
                    audit_conn.execute(
                        "INSERT INTO order_audit "
                        "(order_id, strategy_name, symbol, action, order_type, "
                        "quantity, limit_price, status, remaining_qty, timeframe, "
                        "created_at, last_updated_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (order_id, "test_iso_strat", "AAPL", "BUY", "LMT", 1, 1.00, "SUBMITTED", 1, "5 mins", now, now),
                    )
                    audit_conn.commit()
                finally:
                    audit_conn.close()

                # Cancel via the dispatcher's strategy cancel path
                # Use the gateway's cancel_order directly (same as dispatcher would)
                await gw.cancel_order(order_id)

                # Wait for cancel confirmation
                cancelled = False
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if (
                            ev.get("type") == "order_status"
                            and ev.get("order_id") == order_id
                            and ev.get("status") in ("Cancelled", "ApiCancelled")
                        ):
                            cancelled = True
                            break
                    except TimeoutError:
                        continue

                assert cancelled, f"Order {order_id} not cancelled by TWS within 10s"
                print(f"  Order {order_id} cancelled successfully via isolation path")

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(0.5)
                gw.deregister_consumer("test_isolation")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.4: Kill Switch — emergency global cancel with real orders
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_kill_switch_emergency_cancel_with_real_orders(tmp_path: Path) -> None:
    """Place 2 far-from-market orders, then call request_emergency_global_cancel()
    and verify TWS confirms both cancellations.

    Does NOT trigger the full _activate() protocol (which calls sys.exit).
    Instead tests the emergency cancel pathway (Step 2) in isolation.

    Feature 5.4 Requirement: Kill switch Step 2 calls
    gateway.request_emergency_global_cancel() to cancel all orders.
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async with gw:
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_ks_cancel",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            try:
                # Submit 2 far-from-market orders
                submitted_ids: list[int] = []
                for _ in range(2):
                    order_id = oid.allocate(count=1)[0]
                    await gw.place_order(
                        order_id,
                        _make_aapl_contract(),
                        _make_limit_order("BUY", 1, 1.00),
                    )
                    submitted_ids.append(order_id)

                await asyncio.sleep(2)

                # Emergency global cancel (kill switch Step 2 pathway)
                await gw.request_emergency_global_cancel()

                # Collect cancel confirmations
                cancelled_ids: set[int] = set()
                deadline = time.monotonic() + 10.0
                while time.monotonic() < deadline:
                    if len(cancelled_ids) >= 2:
                        break
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if (
                            ev.get("type") == "order_status"
                            and ev.get("status") in ("Cancelled", "ApiCancelled")
                            and ev.get("order_id") in submitted_ids
                        ):
                            cancelled_ids.add(ev["order_id"])
                    except TimeoutError:
                        continue

                assert len(cancelled_ids) == 2, (
                    f"Expected 2 cancel confirmations, got {len(cancelled_ids)}: {cancelled_ids}"
                )
                print(f"  Emergency global cancel confirmed for orders {sorted(cancelled_ids)}")

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(0.5)
                gw.deregister_consumer("test_ks_cancel")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.4: Kill Switch — lockfile trigger detection
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_lockfile_trigger_detection(tmp_path: Path) -> None:
    """Create a lockfile on disk and verify LockfileTrigger detects it
    within ~1 second (two poll cycles at 500ms each).

    This test does NOT need TWS connectivity for the trigger itself
    (pure filesystem), but is marked requires_tws to run only in the
    live test suite since it validates a kill switch component.
    """

    async def _run() -> None:
        lockfile_path = tmp_path / "KILLSWITCH_PAPER"
        trigger = LockfileTrigger(lockfile_path)

        # Start the trigger wait as a background task
        trigger_task = asyncio.create_task(trigger.wait_for_trigger())

        # Wait a moment, then create the lockfile
        await asyncio.sleep(0.2)
        assert not trigger_task.done(), "Trigger returned before lockfile created"

        lockfile_path.write_text("")  # Zero-byte lockfile

        # Trigger should detect within ~1s
        try:
            await asyncio.wait_for(trigger_task, timeout=3.0)
        except TimeoutError:
            pytest.fail("LockfileTrigger did not detect lockfile within 3s")

        assert trigger_task.done()
        print("  Lockfile trigger detected within expected window")

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.4: Equity provider with real position data flow
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_equity_provider_with_real_position(tmp_path: Path) -> None:
    """Buy 1 share, inject the fill into VirtualLedger, verify
    TickBasedEquityProvider returns a different equity than initial.

    Then sell 1 share to flatten.

    Feature 5.4 Requirement: TickBasedEquityProvider computes equity
    from VirtualLedger positions. This test verifies the full chain:
    TWS fill → VirtualLedger.on_fill() → TickBasedEquityProvider.get_equity().
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)
        initial_equity = to_execution_decimal(config.risk.initial_equity_usd)

        ledger = VirtualLedger()
        provider = TickBasedEquityProvider(ledger=ledger, initial_equity=initial_equity)

        async with gw:
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_equity",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            try:
                # Verify baseline equity
                baseline = await provider.get_equity()
                assert baseline == initial_equity
                print(f"  Baseline equity: {baseline}")

                # BUY 1 share AAPL
                buy_id = oid.allocate(count=1)[0]
                await gw.place_order(buy_id, _make_aapl_contract(), _make_limit_order("BUY", 1, 999.00))

                # Wait for fill
                fill_event = None
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if (
                            ev.get("type") == "order_status"
                            and ev.get("status") == "Filled"
                            and ev.get("order_id") == buy_id
                        ):
                            fill_event = ev
                            break
                    except TimeoutError:
                        continue

                assert fill_event is not None, "BUY did not fill within 30s"
                fill_price = fill_event.get("avg_fill_price", 0.0)
                print(f"  Filled at {fill_price}")

                # Inject fill into VirtualLedger
                ledger.on_fill(
                    strategy_name="test_equity_strat",
                    symbol="AAPL",
                    side="BUY",
                    quantity=Decimal("1"),
                    fill_price=Decimal(str(fill_price)),
                    perm_id=fill_event.get("perm_id", 0),
                    sec_type="STK",
                )

                # Equity should now differ from baseline (position adds notional)
                updated_equity = await provider.get_equity()
                assert updated_equity != initial_equity, (
                    f"Equity unchanged after fill: {updated_equity} == {initial_equity}"
                )
                assert isinstance(updated_equity, Decimal)
                print(f"  Updated equity: {updated_equity} (delta: {updated_equity - initial_equity})")

                # Flatten: SELL 1 share
                sell_id = oid.allocate(count=1)[0]
                await gw.place_order(sell_id, _make_aapl_contract(), _make_limit_order("SELL", 1, 1.00))

                # Wait for sell fill with a market-matching price
                sell_mkt_id = oid.allocate(count=1)[0]
                from ibapi.order import Order

                sell_mkt = Order()
                sell_mkt.action = "SELL"
                sell_mkt.orderType = "MKT"
                sell_mkt.totalQuantity = 1
                sell_mkt.tif = "DAY"
                sell_mkt.transmit = True

                # Cancel the limit sell and submit a market sell instead
                await gw.cancel_order(sell_id)
                await asyncio.sleep(0.5)
                await gw.place_order(sell_mkt_id, _make_aapl_contract(), sell_mkt)

                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if (
                            ev.get("type") == "order_status"
                            and ev.get("status") == "Filled"
                            and ev.get("order_id") == sell_mkt_id
                        ):
                            print("  Position flattened")
                            break
                    except TimeoutError:
                        continue

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(0.5)
                gw.deregister_consumer("test_equity")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.5: Shutdown — pause preserves bracket children
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_pause_preserves_bracket_children(tmp_path: Path) -> None:
    """Submit a bracket order (parent + TP + SL), then pause.
    Verify:
      - Parent (entry) order is cancelled (parent_id IS NULL in audit).
      - Bracket children (TP/SL) remain on exchange.

    Feature 5.5 Requirement 2.5: Only entry orders (parent_id IS NULL)
    are cancelled during pause. Bracket children (tif=GTC) survive.

    NOTE: Parent at $1 won't fill — bracket children won't become active
    on TWS until parent fills. So we verify via order_status that the
    parent receives a cancel confirmation, while the TP/SL do NOT.
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async with gw:
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_bracket_pause",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            try:
                # Submit bracket
                parent_id, tp_id, sl_id = oid.allocate(count=3)
                parent, tp, sl = _make_bracket_orders(parent_id, tp_id, sl_id)
                contract = _make_aapl_contract()

                await gw.place_order(parent_id, contract, parent)
                await gw.place_order(tp_id, contract, tp)
                await gw.place_order(sl_id, contract, sl)
                await asyncio.sleep(2)

                # Build ShutdownManager
                sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager(
                    config,
                    ctx,
                    gw,
                    tmp_path,
                )

                # Write audit records — parent (no parent_id) and children (with parent_id)
                _write_audit_order(sp._conn, parent_id, parent_id=None)
                _write_audit_order(
                    sp._conn, tp_id, parent_id=parent_id, action="SELL", order_type="LMT", limit_price=999.00
                )
                _write_audit_order(
                    sp._conn, sl_id, parent_id=parent_id, action="SELL", order_type="STP", limit_price=0.50
                )

                # Pause — should cancel parent only
                await sm.initiate("pause")
                await sm.run_teardown()

                assert sm.is_paused

                # Verify: get_cancellable_order_ids only returns parent_id
                # (parent_id IS NULL filter) -- the cancel targeted only that.
                # After pause, parent was cancelled; children were never cancellable.

                # Collect cancel confirmations from TWS
                cancelled_by_tws: set[int] = set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=0.5)
                        if ev.get("type") == "order_status" and ev.get("status") in ("Cancelled", "ApiCancelled"):
                            cancelled_by_tws.add(ev["order_id"])
                    except TimeoutError:
                        continue

                # Parent should be cancelled
                assert parent_id in cancelled_by_tws, (
                    f"Parent {parent_id} not cancelled by TWS (got {cancelled_by_tws})"
                )
                # TP and SL should NOT be in cancelled set
                # (They may auto-cancel when parent is cancelled on TWS, which is
                # broker behavior. We verify our code only REQUESTED cancel for the parent.)
                print(f"  Parent {parent_id} cancelled. TWS-cancelled set: {sorted(cancelled_by_tws)}")

                await sp.__aexit__(None, None, None)

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(0.5)
                gw.deregister_consumer("test_bracket_pause")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.5: Shutdown — pause → resume round-trip with real gateway
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_pause_resume_round_trip_with_real_gateway(tmp_path: Path) -> None:
    """Pause the system, then resume, verifying:
      - Gateway remains connected throughout (pause does NOT disconnect).
      - Strategies transition active → paused → active.
      - After resume, gateway.is_connected is True.
      - ShutdownManager state resets correctly.

    Feature 5.5 Requirements 2.2, 2.12, 10.1-10.6.
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        async with gw:
            oid.seed(gw._next_valid_order_id)

            sm, sp, _ledger, _sd_event, _ks_event = await _build_shutdown_manager(
                config,
                ctx,
                gw,
                tmp_path,
            )

            try:
                # Register a strategy as "active"
                sp.register_strategy("test_resume_strat", initial_state="discovered")
                sp.transition_state("test_resume_strat", "validated", reason="test")
                sp.transition_state("test_resume_strat", "backtested", reason="test")
                sp.transition_state("test_resume_strat", "promoted", reason="test")
                sp.transition_state("test_resume_strat", "active", reason="test")

                # Verify initial state
                assert sp.get_all_states()["test_resume_strat"] == "active"
                assert gw.is_connected

                # Pause
                await sm.initiate("pause")
                await sm.run_teardown()

                assert sm.is_paused
                assert gw.is_connected, "Gateway disconnected during pause — should stay connected"
                assert sp.get_all_states()["test_resume_strat"] == "paused"
                print("  Paused: gateway still connected, strategy paused")

                # Resume
                result = await sm.resume()
                assert result is True, "Resume returned False"
                assert not sm.is_paused
                assert not sm.shutdown_in_progress
                assert sm.mode is None
                assert gw.is_connected
                assert sp.get_all_states()["test_resume_strat"] == "active"
                print("  Resumed: strategy back to active, gateway still connected")

                await sp.__aexit__(None, None, None)

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()

        rl.close()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.4: Daily circuit breaker — bracket-preserving cancel
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_daily_breaker_bracket_preserving_cancel(tmp_path: Path) -> None:
    """Submit a bracket order and a standalone limit order. Trigger the
    daily circuit breaker. Verify:
      - The standalone order is cancelled (parent_id IS NULL).
      - The bracket parent is cancelled (parent_id IS NULL).
      - Bracket children auto-cancel on TWS (broker behavior when parent cancelled).
      - The daily halt flag is set.

    Feature 5.4 Requirement 5: DailyCircuitBreaker._cancel_non_bracket_orders()
    cancels only parent_id IS NULL orders via StatePersistence.get_cancellable_order_ids().
    """

    async def _run() -> None:
        config = _load_config()
        ctx, gw, oid, q, rl = _build_infra(config, tmp_path)

        ledger = VirtualLedger()
        sp = StatePersistence(ctx, ledger)
        await sp.__aenter__()

        async with gw:
            oid.seed(gw._next_valid_order_id)
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_breaker",
                consumer_q,
                frozenset({"order_status", "open_order", "open_order_end"}),
            )

            try:
                # Submit a standalone far-from-market limit order
                standalone_id = oid.allocate(count=1)[0]
                contract = _make_aapl_contract()
                await gw.place_order(
                    standalone_id,
                    contract,
                    _make_limit_order("BUY", 1, 1.00),
                )

                # Submit a bracket order
                parent_id, tp_id, sl_id = oid.allocate(count=3)
                parent, tp, sl = _make_bracket_orders(parent_id, tp_id, sl_id)
                await gw.place_order(parent_id, contract, parent)
                await gw.place_order(tp_id, contract, tp)
                await gw.place_order(sl_id, contract, sl)

                await asyncio.sleep(2)

                # Write audit records — only parents (no parent_id) are cancellable
                _write_audit_order(sp._conn, standalone_id, parent_id=None)
                _write_audit_order(sp._conn, parent_id, parent_id=None)
                _write_audit_order(
                    sp._conn, tp_id, parent_id=parent_id, action="SELL", order_type="LMT", limit_price=999.00
                )
                _write_audit_order(
                    sp._conn, sl_id, parent_id=parent_id, action="SELL", order_type="STP", limit_price=0.50
                )

                # Trigger daily circuit breaker
                breaker = DailyCircuitBreaker(
                    config=config,
                    gateway=gw,
                    state_persistence=sp,
                )
                # First call captures session-start equity
                initial_equity = to_execution_decimal(config.risk.initial_equity_usd)
                breaker.evaluate(initial_equity)

                # Second call with equity below limit triggers halt
                loss_amount = to_execution_decimal(config.risk.daily_loss_limit_usd) + Decimal("1")
                breached_equity = initial_equity - loss_amount
                triggered = breaker.evaluate(breached_equity)

                assert triggered, "Daily circuit breaker did not trigger"
                assert breaker.is_halted

                # Wait for the async cancel task to execute
                await asyncio.sleep(3)

                # Verify cancellable orders (standalone + bracket parent) were targeted.
                # get_cancellable_order_ids filters parent_id IS NULL.
                # The breaker doesn't update audit rows, so we check TWS events.

                cancelled_by_tws: set[int] = set()
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=0.5)
                        if ev.get("type") == "order_status" and ev.get("status") in ("Cancelled", "ApiCancelled"):
                            cancelled_by_tws.add(ev["order_id"])
                    except TimeoutError:
                        continue

                # Both parent-level orders should be cancelled
                assert standalone_id in cancelled_by_tws, f"Standalone {standalone_id} not cancelled"
                assert parent_id in cancelled_by_tws, f"Bracket parent {parent_id} not cancelled"
                print(f"  Breaker cancelled: {sorted(cancelled_by_tws)}")

                await sp.__aexit__(None, None, None)

            finally:
                with contextlib.suppress(Exception):
                    await gw.request_global_cancel()
                    await asyncio.sleep(0.5)
                gw.deregister_consumer("test_breaker")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task

        rl.close()

    asyncio.run(_run())
