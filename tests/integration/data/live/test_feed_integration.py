# Feature: live-market-data-feed-bar-aggregator
# Tasks 11.2-11.5: Mocked-gateway integration tests
"""Integration tests for the live market data feed — full tick-to-bar-to-aggregated flow.

Uses MockGateway to simulate tick events, contract details, reconnection,
and gap-fill.  No live TWS connection required.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.request_ids import RequestIdDispenser
from src.data.live.bar_accumulator import TICK_TYPE_LAST, TICK_TYPE_LAST_SIZE
from src.data.live.feed_manager import FeedCapacityError, FeedManager
from tests.unit.data.live.conftest import _noop_create_task


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_context() -> MagicMock:
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "trading_mode": "paper",
        },
        data={
            "base_bar_interval": "5 mins",
            "aggregation_targets": ["5 mins", "15 mins", "1 hour"],
        },
    )
    ctx = MagicMock()
    ctx.config = config
    ctx.request_id_dispenser = RequestIdDispenser(start_id=9000)
    return ctx


def _make_gateway() -> MagicMock:
    gw = MagicMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    gw.request_market_data = AsyncMock()
    gw.cancel_market_data = AsyncMock()
    gw.request_contract_details = AsyncMock()
    gw.request_historical_data = AsyncMock()
    return gw


def _make_contract(con_id: int = 265598, symbol: str = "AAPL") -> MagicMock:
    c = MagicMock()
    c.conId = con_id
    c.symbol = symbol
    return c


async def _subscribe(
    fm: FeedManager,
    con_id: int = 265598,
    symbol: str = "AAPL",
    consumer_name: str = "strat_a",
    timeframe: str = "5 mins",
) -> tuple[MagicMock, asyncio.Queue[dict[str, Any]]]:
    contract = _make_contract(con_id, symbol)
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
    with (
        patch.object(fm, "_request_contract_details", new_callable=AsyncMock, return_value=None),
        patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task),
    ):
        await fm.subscribe(contract, consumer_name, q, timeframe, 50)
    return contract, q


def _tick_price_event(req_id: int, price: float, ts: datetime) -> dict[str, Any]:
    return {
        "type": "tick_price",
        "req_id": req_id,
        "tick_type": TICK_TYPE_LAST,
        "price": price,
        "timestamp": ts,
        "attribs": {},
    }


def _tick_size_event(req_id: int, size: float) -> dict[str, Any]:
    return {
        "type": "tick_size",
        "req_id": req_id,
        "tick_type": TICK_TYPE_LAST_SIZE,
        "size": size,
        "timestamp": datetime.now(tz=UTC),
    }


# ══════════════════════════════════════════════════════════════════════════════
# 11.2: Full tick-to-aggregated-bar flow
# ══════════════════════════════════════════════════════════════════════════════


class TestTickToAggregatedBarFlow:
    """Full flow: subscribe → tick events → timer → base bar → aggregator → consumer."""

    def test_ticks_produce_base_bar_in_consumer_queue(self) -> None:
        """Tick price + size → timer fire → base bar delivered to consumer."""

        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            contract, queue = await _subscribe(fm)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            req_id = sub.req_id

            # Feed ticks
            ts = datetime(2024, 6, 15, 14, 1, 0, tzinfo=UTC)
            fm._handle_tick_price(_tick_price_event(req_id, 150.0, ts))
            fm._handle_tick_size(_tick_size_event(req_id, 100.0))
            fm._handle_tick_price(_tick_price_event(req_id, 155.0, ts))
            fm._handle_tick_size(_tick_size_event(req_id, 200.0))

            # Fire the accumulator timer manually
            sub.accumulator._current_bar_timestamp = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)
            sub.accumulator._on_timer_fire()

            # Bar should be in the consumer queue
            assert not queue.empty()
            bar = queue.get_nowait()

            assert bar["timeframe"] == "5 mins"
            assert bar["open"] == 150.0
            assert bar["high"] == 155.0
            assert bar["low"] == 150.0
            assert bar["close"] == 155.0
            assert bar["volume"] == pytest.approx(300.0)
            assert bar["synthetic"] is False

        asyncio.run(_run())

    def test_3_base_bars_produce_15min_aggregated(self) -> None:
        """Feed 3 sets of ticks → 3 base bars → 1 aggregated 15-min bar."""

        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            # Subscribe to 15-min timeframe
            contract = _make_contract()
            q_15m: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
            with (
                patch.object(fm, "_request_contract_details", new_callable=AsyncMock, return_value=None),
                patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task),
            ):
                await fm.subscribe(contract, "strat_15m", q_15m, "15 mins", 50)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            req_id = sub.req_id

            # Produce 3 base bars by feeding ticks + firing timer
            for i in range(3):
                ts = datetime(2024, 6, 15, 14, i * 5 + 1, 0, tzinfo=UTC)
                fm._handle_tick_price(_tick_price_event(req_id, 100.0 + i, ts))
                fm._handle_tick_size(_tick_size_event(req_id, 500.0))

                bar_ts = datetime(2024, 6, 15, 14, i * 5, 0, tzinfo=UTC)
                sub.accumulator._current_bar_timestamp = bar_ts
                sub.accumulator._on_timer_fire()

            # 15-min queue should have 1 aggregated bar
            assert not q_15m.empty()
            agg_bar = q_15m.get_nowait()
            assert agg_bar["timeframe"] == "15 mins"
            assert agg_bar["open"] == 100.0
            assert agg_bar["close"] == 102.0

        asyncio.run(_run())

    def test_bar_dict_format_matches_canonical_schema(self) -> None:
        """Emitted bar has all required fields per design doc."""

        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            _, queue = await _subscribe(fm)
            con_id = 265598
            sub = fm._subscriptions[con_id]
            req_id = sub.req_id

            ts = datetime(2024, 6, 15, 14, 1, 0, tzinfo=UTC)
            fm._handle_tick_price(_tick_price_event(req_id, 150.0, ts))
            fm._handle_tick_size(_tick_size_event(req_id, 100.0))

            sub.accumulator._current_bar_timestamp = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)
            sub.accumulator._on_timer_fire()

            bar = queue.get_nowait()
            required_keys = {
                "type",
                "con_id",
                "symbol",
                "timeframe",
                "timestamp",
                "open",
                "high",
                "low",
                "close",
                "volume",
                "synthetic",
            }
            assert required_keys <= set(bar.keys())
            assert bar["type"] == "bar"
            assert isinstance(bar["timestamp"], datetime)
            assert bar["timestamp"].tzinfo is not None

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# 11.3: Reconnection → gap-fill → re-aggregate → resume
# ══════════════════════════════════════════════════════════════════════════════


class TestReconnectionGapFillFlow:
    """Subscribe → bars → connection_closed → reconnection_complete → gap-fill."""

    def test_connection_closed_pauses_all_feeds(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            await _subscribe(fm)

            fm._handle_connection_closed({"type": "connection_closed", "timestamp": datetime.now(tz=UTC)})

            sub = fm._subscriptions[265598]
            assert sub.is_paused is True
            assert sub.is_stale is True

        asyncio.run(_run())

    def test_reconnection_triggers_gap_fill(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            await _subscribe(fm)

            # Mock gap-fill to track invocation
            with patch.object(fm._gap_fill, "fill_gaps", new_callable=AsyncMock) as mock_fill:
                mock_fill.return_value = MagicMock(failed_contracts=[])
                await fm._handle_reconnection_complete(
                    {
                        "type": "reconnection_complete",
                        "timestamp": datetime.now(tz=UTC),
                        "resubscribed_count": 1,
                    }
                )

            mock_fill.assert_awaited_once()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# 11.4: Staleness → cancel → re-subscribe → recovery
# ══════════════════════════════════════════════════════════════════════════════


class TestStalenessRecoveryFlow:
    """Staleness detection → cancel feed → re-subscribe with new req_id."""

    def test_cancel_and_resubscribe_changes_req_id(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            await _subscribe(fm)
            sub = fm._subscriptions[265598]
            old_req_id = sub.req_id

            with patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task):
                await fm._cancel_and_resubscribe(sub)

            # req_id should have changed
            assert sub.req_id != old_req_id
            # cancel was called with old req_id
            gw.cancel_market_data.assert_awaited()
            # new request_market_data was called
            assert gw.request_market_data.await_count >= 2  # original + re-sub

        asyncio.run(_run())

    def test_no_bars_delivered_while_stale(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            _, queue = await _subscribe(fm)
            sub = fm._subscriptions[265598]
            sub.is_stale = True

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": 265598,
                "symbol": "AAPL",
                "timeframe": "",
                "timestamp": datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
                "open": 100.0,
                "high": 105.0,
                "low": 95.0,
                "close": 102.0,
                "volume": 1000.0,
                "synthetic": False,
            }
            fm._on_base_bar_completed(265598, bar)

            assert queue.empty()

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# 11.5: Multi-consumer and 100-feed cap
# ══════════════════════════════════════════════════════════════════════════════


class TestMultiConsumerRouting:
    """Multiple consumers on same contract get correct timeframe bars."""

    def test_base_and_15min_consumers_get_own_bars(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            contract = _make_contract()
            q_5m: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
            q_15m: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)

            with (
                patch.object(fm, "_request_contract_details", new_callable=AsyncMock, return_value=None),
                patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task),
            ):
                await fm.subscribe(contract, "strat_5m", q_5m, "5 mins", 50)
                await fm.subscribe(contract, "strat_15m", q_15m, "15 mins", 50)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            req_id = sub.req_id

            # Produce 3 base bars
            for i in range(3):
                ts = datetime(2024, 6, 15, 14, i * 5 + 1, 0, tzinfo=UTC)
                fm._handle_tick_price(_tick_price_event(req_id, 100.0 + i, ts))
                fm._handle_tick_size(_tick_size_event(req_id, 500.0))
                sub.accumulator._current_bar_timestamp = datetime(2024, 6, 15, 14, i * 5, 0, tzinfo=UTC)
                sub.accumulator._on_timer_fire()

            # 5-min consumer should have 3 bars
            bars_5m = []
            while not q_5m.empty():
                bars_5m.append(q_5m.get_nowait())
            assert len(bars_5m) == 3

            # 15-min consumer should have 1 aggregated bar
            bars_15m = []
            while not q_15m.empty():
                bars_15m.append(q_15m.get_nowait())
            assert len(bars_15m) == 1
            assert bars_15m[0]["timeframe"] == "15 mins"

        asyncio.run(_run())


class TestFeedCapIntegration:
    """100-feed cap enforcement in integration context."""

    def test_101st_contract_raises_feed_capacity_error(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ctx = _make_context()
            fm = FeedManager(gateway=gw, context=ctx)

            for i in range(100):
                await _subscribe(fm, con_id=i, symbol=f"SYM{i}", consumer_name=f"s{i}")

            with pytest.raises(FeedCapacityError):
                await _subscribe(fm, con_id=999, symbol="OVER", consumer_name="s_over")

        asyncio.run(_run())
