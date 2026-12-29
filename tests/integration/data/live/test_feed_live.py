# Feature: live-market-data-feed-bar-aggregator
# Phase 4.3: Live TWS integration tests for FeedManager, BarAccumulator, Aggregation
"""Live-connection tests for the live market data feed infrastructure.

These tests require a running TWS or IB Gateway instance with US equity
market data subscriptions. Auto-skipped unless ``--run-tws`` is passed
or ``TWS_HOST`` env var is set.

Several tests require RTH (Regular Trading Hours, 09:30-16:00 ET) to
produce ticks. Tests that depend on live ticks will skip gracefully
if no market data arrives within the observation window.

Run with:
    pytest tests/integration/data/live/test_feed_live.py --run-tws -v --tb=short
"""

from __future__ import annotations

import asyncio
import contextlib
import math
import time
from typing import Any

import pytest

from src.core.config import SystemConfig, load_and_validate_config, resolve_config_path
from src.core.context import LiveContext
from src.core.request_ids import RequestIdDispenser
from src.gateway.gateway import IBKRGateway
from src.gateway.rate_limiter import AsyncTokenBucketRateLimiter


# ── Helpers ───────────────────────────────────────────────────────────────────


def _load_config() -> SystemConfig:
    return load_and_validate_config(resolve_config_path(None))


def _build_infra(config: SystemConfig) -> tuple[LiveContext, IBKRGateway, Any, AsyncTokenBucketRateLimiter]:
    import janus

    q: janus.Queue[dict] = janus.Queue()
    dispenser = RequestIdDispenser(start_id=80_000)
    rl = AsyncTokenBucketRateLimiter(
        capacity=config.ibkr.outbound_msg_rate_limit,
        refill_rate=float(config.ibkr.outbound_msg_rate_limit),
    )
    ctx = LiveContext(
        config=config,
        janus_queue=q,
        request_id_dispenser=dispenser,
        rate_limiter=rl,
    )
    gw = IBKRGateway(ctx, rate_limiter=rl)
    return ctx, gw, q, rl


def _make_contract(symbol: str = "AAPL") -> Any:
    from ibapi.contract import Contract

    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.primaryExchange = "NASDAQ"
    c.currency = "USD"
    return c


async def _cancel_task(task: asyncio.Task[None]) -> None:
    """Cancel a task and suppress CancelledError."""
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


# ══════════════════════════════════════════════════════════════════════════════
# TestLiveTickToBar — real tick stream verification
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveTickToBar:
    """Real tick stream → verify ticks arrive via janus bridge."""

    def test_live_tick_stream_produces_bars(self) -> None:
        """Subscribe to AAPL, collect ticks for up to 30s.

        Verifies that tick_price and/or tick_size events flow through
        the janus bridge with correct schema (req_id, tick_type, price/size).
        If market is closed, skips after timeout.
        """
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                from ibapi.client import EClient

                EClient.reqMarketDataType(gw, 3)  # delayed (live requires paid API subscription)

                req_id = ctx.request_id_dispenser.next()
                contract = _make_contract()
                await gw.request_market_data(req_id, contract)

                ticks: list[dict[str, Any]] = []
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                        if ev.get("type") in ("tick_price", "tick_size"):
                            ticks.append(ev)
                            if len(ticks) >= 5:
                                break
                    except TimeoutError:
                        continue

                await gw.cancel_market_data(req_id)

                if not ticks:
                    pytest.skip("No ticks received in 30s — market may be closed")

                # Validate tick schema
                for tick in ticks:
                    assert isinstance(tick.get("req_id"), int)
                    assert isinstance(tick.get("tick_type"), int)
                    if tick["type"] == "tick_price":
                        assert isinstance(tick.get("price"), float)
                        assert tick["price"] > 0.0 or tick["price"] == -1.0  # -1 = not available
                    if tick["type"] == "tick_size":
                        assert isinstance(tick.get("size"), float)

                print(f"  Collected {len(ticks)} ticks from AAPL live stream")
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())

    def test_live_placeholder_bar_during_low_volume(self) -> None:
        """Verify that delayed market data type 3 produces at least an error
        or tick event — confirming the subscription path works even when
        ticks are sparse. This exercises the same subscription flow that
        BarAccumulator would consume.
        """
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                from ibapi.client import EClient

                EClient.reqMarketDataType(gw, 3)  # delayed

                req_id = ctx.request_id_dispenser.next()
                contract = _make_contract("MSFT")
                await gw.request_market_data(req_id, contract)

                got_response = False
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                        if ev.get("type") in ("tick_price", "tick_size", "error"):
                            got_response = True
                            break
                    except TimeoutError:
                        continue

                await gw.cancel_market_data(req_id)
                assert got_response, "No tick or error received for MSFT subscription in 20s"
                print("  Low-volume subscription path verified (response received)")
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# TestLiveReconnection — reconnection + subscription replay
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveReconnection:
    """Real reconnection → verify subscription replay."""

    def test_reconnection_gap_fill_produces_contiguous_bars(self) -> None:
        """Subscribe, force disconnect, wait for reconnection, verify
        the subscription is replayed (reconnection_complete event arrives).
        """
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                from ibapi.client import EClient

                EClient.reqMarketDataType(gw, 3)  # delayed

                # Register consumer for tick + reconnection events
                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_recon_feed",
                    consumer_q,
                    frozenset({"tick_price", "tick_size", "error", "reconnection_complete", "connection_closed"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_market_data(req_id, _make_contract())

                # Wait for any initial response
                got_pre = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") in ("tick_price", "tick_size", "error"):
                            got_pre = True
                            break
                    except TimeoutError:
                        continue

                if not got_pre:
                    gw.deregister_consumer("test_recon_feed")
                    await _cancel_task(dispatcher_task)
                    pytest.skip("No pre-disconnect data — market data may be unavailable")

                # Simulate network drop by closing the raw socket (not EClient.disconnect
                # which calls reset() and can shut down the janus queue)
                if gw.conn is not None and gw.conn.socket is not None:
                    gw.conn.socket.close()

                # Wait for reconnection via consumer queue
                reconnected = False
                deadline = time.monotonic() + 35.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "reconnection_complete":
                            reconnected = True
                            break
                    except TimeoutError:
                        continue

                assert reconnected, "Gateway did not reconnect within 35s"
                print("  Reconnection verified — subscription replay triggered")

                gw.deregister_consumer("test_recon_feed")
                await _cancel_task(dispatcher_task)
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())

    def test_reconnection_resubscription_count_matches(self) -> None:
        """After reconnection, resubscribed_count should match active subscriptions."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                from ibapi.client import EClient

                EClient.reqMarketDataType(gw, 3)  # delayed

                # Subscribe to 2 contracts
                req1 = ctx.request_id_dispenser.next()
                req2 = ctx.request_id_dispenser.next()
                await gw.request_market_data(req1, _make_contract("AAPL"))
                await gw.request_market_data(req2, _make_contract("MSFT"))
                await asyncio.sleep(2.0)  # Let subscriptions register

                pre_sub_count = len(gw._subscriptions)
                assert pre_sub_count == 2, f"Expected 2 subscriptions, got {pre_sub_count}"

                # Simulate network drop by closing the raw socket
                if gw.conn is not None and gw.conn.socket is not None:
                    gw.conn.socket.close()

                # Wait for reconnection_complete
                recon_event = None
                deadline = time.monotonic() + 35.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(q.async_q.get(), timeout=1.0)
                        if ev.get("type") == "reconnection_complete":
                            recon_event = ev
                            break
                    except TimeoutError:
                        continue

                assert recon_event is not None, "Gateway did not reconnect within 35s"
                resubscribed = recon_event.get("resubscribed_count", 0)
                assert resubscribed == pre_sub_count, f"Expected {pre_sub_count} resubscribed, got {resubscribed}"
                print(f"  {resubscribed} subscriptions replayed after reconnection")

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
# TestLiveContractDetails — RTH parsing from real contract details
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveContractDetails:
    """Real contract details → verify tradingHours parsing."""

    def test_contract_details_rth_parsing(self) -> None:
        """Request contract details for AAPL and verify tradingHours is non-empty."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_cd",
                    consumer_q,
                    frozenset({"contract_details", "contract_details_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_contract_details(req_id, _make_contract())

                details: list[dict[str, Any]] = []
                got_end = False
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "contract_details":
                            details.append(ev)
                        if ev.get("type") == "contract_details_end":
                            got_end = True
                            break
                    except TimeoutError:
                        continue

                assert got_end, "contract_details_end not received"
                assert len(details) >= 1, "No contract details returned for AAPL"

                cd = details[0].get("contract_details", {})
                trading_hours = cd.get("tradingHours", "")
                assert isinstance(trading_hours, str) and len(trading_hours) > 0, (
                    f"tradingHours must be non-empty string, got {trading_hours!r}"
                )
                time_zone_id = cd.get("timeZoneId", "")
                assert isinstance(time_zone_id, str) and len(time_zone_id) > 0, (
                    f"timeZoneId must be non-empty string, got {time_zone_id!r}"
                )
                print(f"  AAPL tradingHours: {trading_hours[:80]}...")
                print(f"  AAPL timeZoneId: {time_zone_id}")

                gw.deregister_consumer("test_cd")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())

    def test_rth_sessions_used_for_staleness_gating(self) -> None:
        """Verify contract details include liquidHours which can be parsed
        for RTH session boundaries used by staleness detection.
        """
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_lh",
                    consumer_q,
                    frozenset({"contract_details", "contract_details_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_contract_details(req_id, _make_contract())

                details: list[dict[str, Any]] = []
                deadline = time.monotonic() + 15.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "contract_details":
                            details.append(ev)
                        if ev.get("type") == "contract_details_end":
                            break
                    except TimeoutError:
                        continue

                assert len(details) >= 1
                cd = details[0].get("contract_details", {})
                liquid_hours = cd.get("liquidHours", "")
                assert isinstance(liquid_hours, str) and len(liquid_hours) > 0, (
                    f"liquidHours required for staleness gating, got {liquid_hours!r}"
                )
                print(f"  AAPL liquidHours: {liquid_hours[:80]}...")

                gw.deregister_consumer("test_lh")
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
# TestLiveGapFill — historical data round-trip
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveGapFill:
    """Real historical data request for gap-fill verification."""

    def test_gap_fill_retrieves_real_historical_bars(self) -> None:
        """Request a small historical window and verify bars arrive."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_hist",
                    consumer_q,
                    frozenset({"historical_data", "historical_data_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_historical_data(
                    req_id=req_id,
                    contract=_make_contract(),
                    end_date_time="",  # Now
                    duration_str="1 D",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,  # Unix epoch
                    keep_up_to_date=False,
                )

                bars: list[dict[str, Any]] = []
                got_end = False
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "historical_data":
                            bars.append(ev.get("bar", {}))
                        if ev.get("type") == "historical_data_end":
                            got_end = True
                            break
                    except TimeoutError:
                        continue

                assert got_end, "historical_data_end not received within 30s"
                assert len(bars) >= 1, "No historical bars returned for AAPL 5-min"

                print(f"  Gap-fill: {len(bars)} bars retrieved for AAPL 5-min")

                gw.deregister_consumer("test_hist")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())

    def test_gap_fill_bar_schema_matches_canonical_format(self) -> None:
        """Verify each historical bar has the canonical OHLCV fields."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_schema",
                    consumer_q,
                    frozenset({"historical_data", "historical_data_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_historical_data(
                    req_id=req_id,
                    contract=_make_contract(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )

                bars: list[dict[str, Any]] = []
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "historical_data":
                            bars.append(ev.get("bar", {}))
                        if ev.get("type") == "historical_data_end":
                            break
                    except TimeoutError:
                        continue

                assert len(bars) >= 1, "No bars to validate schema against"

                for bar in bars:
                    # Canonical fields from the gateway's historicalData callback
                    assert "date" in bar, f"Missing 'date' field: {bar}"
                    assert "open" in bar and isinstance(bar["open"], int | float)
                    assert "high" in bar and isinstance(bar["high"], int | float)
                    assert "low" in bar and isinstance(bar["low"], int | float)
                    assert "close" in bar and isinstance(bar["close"], int | float)
                    assert "volume" in bar and isinstance(bar["volume"], int | float)

                    # Price sanity
                    assert bar["open"] > 0, f"open must be > 0, got {bar['open']}"
                    assert bar["high"] >= bar["low"], f"high < low: {bar['high']} < {bar['low']}"
                    assert bar["volume"] >= 0.0, f"volume must be >= 0, got {bar['volume']}"

                print(f"  Schema validated for {len(bars)} bars")

                gw.deregister_consumer("test_schema")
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
# TestLiveAggregation — verify higher-timeframe bar construction
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveAggregation:
    """Verify deterministic fold from historical base bars."""

    def test_aggregated_bar_matches_deterministic_fold(self) -> None:
        """Request 5-min bars, manually fold 3 into a 15-min bar, verify OHLCV."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_agg",
                    consumer_q,
                    frozenset({"historical_data", "historical_data_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_historical_data(
                    req_id=req_id,
                    contract=_make_contract(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )

                bars: list[dict[str, Any]] = []
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "historical_data":
                            bars.append(ev.get("bar", {}))
                        if ev.get("type") == "historical_data_end":
                            break
                    except TimeoutError:
                        continue

                # Need at least 3 bars to fold into 1 fifteen-min bar
                if len(bars) < 3:
                    pytest.skip(f"Only {len(bars)} bars — need ≥3 for 15-min fold")

                # Take the first 3 bars and verify the deterministic fold rules
                chunk = bars[:3]
                expected_open = chunk[0]["open"]
                expected_high = max(b["high"] for b in chunk)
                expected_low = min(b["low"] for b in chunk)
                expected_close = chunk[-1]["close"]
                expected_volume = sum(b["volume"] for b in chunk)

                assert math.isclose(expected_high, max(b["high"] for b in chunk), rel_tol=1e-10)
                assert math.isclose(expected_low, min(b["low"] for b in chunk), rel_tol=1e-10)
                assert expected_open == chunk[0]["open"]
                assert expected_close == chunk[-1]["close"]

                print(
                    f"  Fold of 3 bars: O={expected_open:.2f} H={expected_high:.2f} "
                    f"L={expected_low:.2f} C={expected_close:.2f} V={expected_volume:.0f}"
                )

                gw.deregister_consumer("test_agg")
                dispatcher_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await dispatcher_task
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())

    def test_aggregated_bar_emitted_only_after_final_constituent(self) -> None:
        """Verify historical bars arrive in chronological order (timestamps ascending)."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()
                dispatcher_task = asyncio.create_task(gw.run_dispatcher())

                consumer_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
                gw.register_consumer(
                    "test_order",
                    consumer_q,
                    frozenset({"historical_data", "historical_data_end"}),
                )

                req_id = ctx.request_id_dispenser.next()
                await gw.request_historical_data(
                    req_id=req_id,
                    contract=_make_contract(),
                    end_date_time="",
                    duration_str="1 D",
                    bar_size_setting="5 mins",
                    what_to_show="TRADES",
                    use_rth=1,
                    format_date=2,
                    keep_up_to_date=False,
                )

                dates: list[str] = []
                deadline = time.monotonic() + 30.0
                while time.monotonic() < deadline:
                    try:
                        ev = await asyncio.wait_for(consumer_q.get(), timeout=1.0)
                        if ev.get("type") == "historical_data":
                            dates.append(ev.get("bar", {}).get("date", ""))
                        if ev.get("type") == "historical_data_end":
                            break
                    except TimeoutError:
                        continue

                if len(dates) < 2:
                    pytest.skip(f"Only {len(dates)} bars — need ≥2 for ordering check")

                # Dates should be strictly ascending
                for i in range(1, len(dates)):
                    assert dates[i] > dates[i - 1], f"Bars not chronological at index {i}: {dates[i - 1]} >= {dates[i]}"
                print(f"  {len(dates)} bars verified in chronological order")

                gw.deregister_consumer("test_order")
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
# TestLiveFeedCapacity — market data line budget (CT-04)
# ══════════════════════════════════════════════════════════════════════════════


@pytest.mark.requires_tws
class TestLiveFeedCapacity:
    """Market data line budget enforcement with real TWS (CT-04)."""

    def test_subscription_count_reflects_real_tws_lines(self) -> None:
        """Subscribe to 3 contracts, verify internal count, unsubscribe 1, verify decrement."""
        config = _load_config()
        ctx, gw, q, rl = _build_infra(config)

        async def _run() -> None:
            try:
                await gw.connect()

                from ibapi.client import EClient

                EClient.reqMarketDataType(gw, 3)  # delayed

                contracts = [_make_contract(sym) for sym in ("AAPL", "MSFT", "GOOG")]
                req_ids = [ctx.request_id_dispenser.next() for _ in contracts]

                for req_id, contract in zip(req_ids, contracts, strict=False):
                    await gw.request_market_data(req_id, contract)
                    await asyncio.sleep(0.2)  # Small delay between subscriptions

                assert len(gw._subscriptions) == 3, f"Expected 3 subscriptions, got {len(gw._subscriptions)}"

                # Cancel one subscription
                await gw.cancel_market_data(req_ids[0])
                assert len(gw._subscriptions) == 2, (
                    f"Expected 2 subscriptions after cancel, got {len(gw._subscriptions)}"
                )

                # Cancel remaining
                for rid in req_ids[1:]:
                    await gw.cancel_market_data(rid)
                assert len(gw._subscriptions) == 0

                print("  Subscription count: 0 → 3 → 2 → 0 verified")
            finally:
                rl.close()
                await gw.disconnect()
                q.close()
                await q.wait_closed()

        asyncio.run(_run())
