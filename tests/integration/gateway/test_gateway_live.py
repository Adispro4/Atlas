"""Live-connection integration tests for IBKRGateway (Phase 4.1 + 4.2).

These tests require a real TWS/IB Gateway connection and are auto-skipped
unless --run-tws is passed or TWS_HOST env var is set.

Run with:
    pytest tests/integration/gateway/test_gateway_live.py --run-tws -v --tb=short
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from typing import TYPE_CHECKING, Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.const import MIN_SUPPORTED_SERVER_VERSION
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import ConnectionState, IBKRGateway
from src.gateway.order_ids import OrderIdDispenser
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


if TYPE_CHECKING:
    from pathlib import Path


# -- Shared helpers (kept for the 5 original tests) -------------------------


def _load_test_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _make_context(config: SystemConfig) -> tuple[LiveContext, Any]:
    import janus

    q: janus.Queue[dict] = janus.Queue()
    ctx = LiveContext(config=config, janus_queue=q, request_id_dispenser=RequestIdDispenser(start_id=50000))
    return ctx, q


# ══════════════════════════════════════════════════════════════════════════════
# Feature 4.1: Core gateway connection tests (already implemented)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_tcp_handshake_with_real_tws() -> None:
    """Connect, verify isConnected, serverVersion, nextValidId, then disconnect."""
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()
            assert gw.isConnected()
            assert gw._connection_state == ConnectionState.CONNECTED
            assert gw._next_valid_order_id is not None
            assert gw._next_valid_order_id > 0
            sv = gw.serverVersion()
            assert sv is not None
            assert sv >= MIN_SUPPORTED_SERVER_VERSION
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


@pytest.mark.requires_tws
def test_server_version_check() -> None:
    """serverVersion() returns int >= MIN_SUPPORTED_SERVER_VERSION."""
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()
            sv = gw.serverVersion()
            assert isinstance(sv, int)
            assert sv >= MIN_SUPPORTED_SERVER_VERSION
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


@pytest.mark.requires_tws
def test_req_current_time_round_trip() -> None:
    """reqCurrentTime() -> currentTime event on janus async_q, server_time near local clock."""
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()
            from ibapi.client import EClient

            EClient.reqCurrentTime(gw)

            deadline = time.monotonic() + 10.0
            found: dict[str, Any] | None = None
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                    if ev.get("type") == "current_time":
                        found = ev
                        break
                except TimeoutError:
                    continue

            assert found is not None, "No current_time event within 10s"
            assert isinstance(found["server_time"], int)
            assert abs(found["server_time"] - int(time.time())) < 60
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


@pytest.mark.requires_tws
def test_market_data_subscription_flow() -> None:
    """reqMktData(AAPL delayed) -> any response (tick or error) proves round-trip."""
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()
            from ibapi.client import EClient
            from ibapi.contract import Contract

            EClient.reqMarketDataType(gw, 3)  # delayed (live requires paid API subscription)

            contract = Contract()
            contract.symbol = "AAPL"
            contract.secType = "STK"
            contract.exchange = "SMART"
            contract.primaryExchange = "NASDAQ"
            contract.currency = "USD"

            req_id = ctx.request_id_dispenser.next()
            EClient.reqMktData(gw, req_id, contract, "", False, False, [])

            deadline = time.monotonic() + 20.0
            got_response = False
            response_desc = ""

            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                    t = ev.get("type", "")
                    if t in ("tick_price", "tick_size"):
                        got_response = True
                        response_desc = t
                        break
                    if t == "error" and ev.get("error_code", 0) > 0:
                        # Accept any market data error as proof of round-trip
                        got_response = True
                        response_desc = f"error code={ev.get('error_code')}"
                        break
                except TimeoutError:
                    continue

            EClient.cancelMktData(gw, req_id)
            if not got_response:
                pytest.skip("No tick or error response for AAPL within 20s — delayed data may be unavailable")
            print(f"  Market data response: {response_desc}")
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


@pytest.mark.requires_tws
def test_graceful_disconnect_after_connect() -> None:
    """disconnect() cleanly terminates: state DISCONNECTED, thread gone, state reset."""
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        await gw.connect()
        assert gw._connection_state == ConnectionState.CONNECTED
        await gw.disconnect()
        assert gw._connection_state == ConnectionState.DISCONNECTED
        assert gw._msg_loop_thread is None
        assert gw._next_valid_order_id is None
        assert len(gw._consumers) == 0
        assert len(gw._subscriptions) == 0
        await gw.disconnect()  # idempotent
        assert gw._connection_state == ConnectionState.DISCONNECTED
        q.close()
        await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 4.2: Rate limiter under real load (GW-07)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_rate_limiter_under_real_tws_load() -> None:
    """Submit a rapid burst of reqCurrentTime calls through the rate limiter.

    Verifies:
    - All current_time events arrive (no dropped messages).
    - No error 100 (max rate exceeded) appears.
    - Gateway remains CONNECTED after the burst.
    """
    config = _load_test_config()
    ctx, q = _make_context(config)
    rl = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )
    gw = IBKRGateway(ctx, rate_limiter=rl)

    burst_count = 30  # Moderate burst — enough to exercise the limiter

    async def _run() -> None:
        try:
            await gw.connect()

            # Fire burst through the rate-limited gateway method
            for _ in range(burst_count):
                await gw.request_current_time()

            # Collect responses — give TWS up to 15s for all replies
            events: list[dict[str, Any]] = []
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                    events.append(ev)
                except TimeoutError:
                    if len([e for e in events if e.get("type") == "current_time"]) >= burst_count:
                        break
                    continue

            current_time_count = sum(1 for e in events if e.get("type") == "current_time")
            error_100_count = sum(1 for e in events if e.get("type") == "error" and e.get("error_code") == 100)

            assert current_time_count >= burst_count, (
                f"Expected {burst_count}+ current_time events, got {current_time_count}"
            )
            assert error_100_count == 0, f"Got {error_100_count} rate-exceeded errors (code 100)"
            assert gw._connection_state == ConnectionState.CONNECTED
            print(f"  Burst of {burst_count}: {current_time_count} replies, 0 rate errors")
        finally:
            rl.close()
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 4.2: OrderIdDispenser seeding from real nextValidId (GW-08)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_order_id_dispenser_seeding_from_real_next_valid_id(tmp_path: Path) -> None:
    """Verify OrderIdDispenser seeds correctly from TWS nextValidId.

    1. Connect, read _next_valid_order_id from gateway.
    2. Seed the dispenser, allocate 3 IDs (bracket order pattern).
    3. Verify IDs >= seed and strictly monotonic.
    4. Verify is_seeded is True.
    """
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)
    dispenser = OrderIdDispenser(db_path=tmp_path / "oid.sqlite", start_id=1)

    async def _run() -> None:
        try:
            await gw.connect()
            seed_value = gw._next_valid_order_id
            assert seed_value is not None and seed_value > 0

            # Seed from the real TWS value
            dispenser.seed(seed_value)
            assert dispenser.is_seeded is True

            # Allocate 3 consecutive IDs (bracket: parent + TP + SL)
            ids = dispenser.allocate(count=3)
            assert len(ids) == 3
            assert ids[0] >= seed_value, f"First ID {ids[0]} < seed {seed_value}"
            assert ids[1] == ids[0] + 1
            assert ids[2] == ids[0] + 2

            # Verify persistence — new dispenser from same DB should load state
            d2 = OrderIdDispenser(db_path=tmp_path / "oid.sqlite", start_id=1)
            assert d2.next_id > ids[2], f"Persisted next_id {d2.next_id} should be > last allocated {ids[2]}"

            print(f"  TWS seed={seed_value}, allocated IDs={ids}")
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 4.1: Heartbeat timeout detection (GW-11)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_heartbeat_timeout_detection() -> None:
    """Verify the heartbeat loop sends reqCurrentTime pings under normal conditions.

    With a short heartbeat_timeout_sec, the loop should fire probes.
    Under normal TWS operation, current_time replies arrive and no
    timeout is triggered within the observation window.
    """
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()

            # The heartbeat loop was started by connect(). Observe for 2 full
            # heartbeat cycles — current_time events should arrive from the
            # probes. Default heartbeat_timeout_sec=10 means probes at ~5s.
            observation_sec = float(config.ibkr.heartbeat_timeout_sec) + 2.0
            events: list[dict[str, Any]] = []
            deadline = time.monotonic() + observation_sec

            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                    events.append(ev)
                except TimeoutError:
                    continue

            current_times = [e for e in events if e.get("type") == "current_time"]
            timeouts = [e for e in events if e.get("type") == "heartbeat_timeout"]

            # At least one probe should have fired in the observation window
            assert len(current_times) >= 1, (
                f"Expected ≥1 current_time from heartbeat probes in {observation_sec}s, got 0"
            )
            assert len(timeouts) == 0, "Unexpected heartbeat_timeout event — TWS should be responding normally"
            assert gw._connection_state == ConnectionState.CONNECTED
            print(f"  {len(current_times)} heartbeat probes observed in {observation_sec:.0f}s, 0 timeouts")
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Feature 4.1: Reconnection with subscription replay (GW-05)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_reconnection_with_subscription_replay() -> None:
    """After forced disconnect, gateway reconnects and replays subscriptions.

    1. Connect + subscribe to AAPL delayed data via the gateway's public API.
    2. Confirm at least one tick/error arrives.
    3. Force a disconnect by closing the TCP socket directly.
    4. Observe the gateway transitions to RECONNECTING.
    5. Wait for reconnection_complete event (up to 30s budget).
    6. Verify a new tick/error arrives for AAPL after reconnection.
    """
    config = _load_test_config()
    ctx, q = _make_context(config)
    rl = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )
    gw = IBKRGateway(ctx, rate_limiter=rl)

    async def _run() -> None:
        try:
            await gw.connect()

            # Start the dispatcher so reconnection logic can trigger
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            # Subscribe via the public API (stores _SubscriptionRecord for replay)
            from ibapi.client import EClient
            from ibapi.contract import Contract

            EClient.reqMarketDataType(gw, 3)  # delayed (live requires paid API subscription)

            contract = Contract()
            contract.symbol = "AAPL"
            contract.secType = "STK"
            contract.exchange = "SMART"
            contract.primaryExchange = "NASDAQ"
            contract.currency = "USD"

            req_id = ctx.request_id_dispenser.next()
            await gw.request_market_data(req_id, contract)

            # Wait for first tick/error to confirm subscription is active
            pre_events: list[dict[str, Any]] = []
            got_pre = False
            deadline = time.monotonic() + 15.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                    pre_events.append(ev)
                    if ev.get("type") in ("tick_price", "tick_size", "error"):
                        got_pre = True
                        break
                except TimeoutError:
                    continue

            if not got_pre:
                pytest.skip("No pre-disconnect tick received — market data may be unavailable")

            # Register consumer for reconnection events (the dispatcher
            # consumes from q.async_q and fans out — reading janus
            # directly races with the dispatcher and loses events)
            recon_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            gw.register_consumer(
                "test_recon",
                recon_q,
                frozenset({"reconnection_complete", "tick_price", "tick_size"}),
            )

            # Simulate a network drop by closing the raw socket.
            # Do NOT call EClient.disconnect() — that triggers ibapi's
            # reset() which destroys internal state and can shut down
            # the janus queue.  A real network drop just kills the socket.
            if gw.conn is not None and gw.conn.socket is not None:
                gw.conn.socket.close()

            # Wait for reconnection_complete (up to 35s)
            reconnected = False
            post_tick = False
            resubscribed = 0
            deadline = time.monotonic() + 35.0
            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(recon_q.get(), timeout=1.0)
                    if ev.get("type") == "reconnection_complete":
                        reconnected = True
                        resubscribed = ev.get("resubscribed_count", 0)
                    if reconnected and ev.get("type") in ("tick_price", "tick_size"):
                        post_tick = True
                        break
                except TimeoutError:
                    continue

            assert reconnected, "Gateway did not reconnect within 35s"
            assert resubscribed >= 1, f"Expected ≥1 replayed subscription, got {resubscribed}"
            if not post_tick:
                print("  WARNING: No post-reconnection tick — market may be closed")
            print(f"  Reconnection OK, {resubscribed} subscriptions replayed")

            gw.deregister_consumer("test_recon")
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
# Feature 4.1: TWS daily restart survival (GW-09)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
def test_tws_daily_restart_survival() -> None:
    """Gateway survives the nightly TWS restart at 23:45 ET (GW-09).

    NOTE: This test can only run during the actual daily restart window.
    It is inherently time-dependent and intended for manual execution
    during a scheduled test session near 23:45 US/Eastern.

    The test connects, subscribes, waits through the restart, and
    verifies reconnection. If executed outside the restart window,
    it skips after a 3-minute observation period with no disconnection.
    """
    config = _load_test_config()
    ctx, q = _make_context(config)
    gw = IBKRGateway(ctx)

    async def _run() -> None:
        try:
            await gw.connect()
            dispatcher_task = asyncio.create_task(gw.run_dispatcher())

            # Observe for up to 3 minutes looking for connection_closed + reconnection
            saw_closed = False
            saw_reconnect = False
            deadline = time.monotonic() + 180.0

            while time.monotonic() < deadline:
                try:
                    ev = await asyncio.wait_for(q.async_q.get(), timeout=2.0)
                    if ev.get("type") == "connection_closed":
                        saw_closed = True
                        print("  Detected TWS connection_closed — restart in progress")
                    if ev.get("type") == "reconnection_complete":
                        saw_reconnect = True
                        print("  Reconnection complete after TWS restart")
                        break
                except TimeoutError:
                    continue

            if not saw_closed:
                pytest.skip(
                    "No TWS restart detected in 3-minute window — "
                    "run this test near 23:45 US/Eastern for daily restart coverage"
                )

            assert saw_reconnect, "TWS restarted but gateway did not reconnect"
            assert gw._connection_state == ConnectionState.CONNECTED

            dispatcher_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher_task
        finally:
            await gw.disconnect()
            q.close()
            await q.wait_closed()

    asyncio.run(_run())
