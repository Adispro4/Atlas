# Feature: live-market-data-feed-bar-aggregator
# Tasks 8.5-8.7: Unit tests for FeedManager
"""Unit tests for FeedManager — subscription lifecycle, bar delivery, staleness, last-price.

All tests use a MockGateway and mock LiveContext.  asyncio.sleep is
patched where needed.  No real event loop or TWS connection required.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.core.config import SystemConfig
from src.core.request_ids import RequestIdDispenser
from src.data.live.feed_manager import FeedCapacityError, FeedManager
from tests.unit.data.live.conftest import _noop_create_task


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_mock_context() -> MagicMock:
    """Create a mock LiveContext with real RequestIdDispenser and minimal config."""
    config = SystemConfig(
        ibkr={
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "trading_mode": "paper",
        },
    )
    ctx = MagicMock()
    ctx.config = config
    ctx.request_id_dispenser = RequestIdDispenser(start_id=7000)
    return ctx


def _make_mock_gateway() -> MagicMock:
    """Create a mock gateway with async methods."""
    gw = MagicMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    gw.request_market_data = AsyncMock()
    gw.cancel_market_data = AsyncMock()
    gw.request_contract_details = AsyncMock()
    gw.request_historical_data = AsyncMock()
    return gw


def _make_contract(con_id: int = 265598, symbol: str = "AAPL") -> MagicMock:
    """Create a mock contract with conId and symbol."""
    contract = MagicMock()
    contract.conId = con_id
    contract.symbol = symbol
    return contract


def _make_feed_manager(
    *,
    gateway: MagicMock | None = None,
    context: MagicMock | None = None,
) -> tuple[FeedManager, MagicMock, MagicMock]:
    """Create a FeedManager with mock gateway and context."""
    gw = gateway or _make_mock_gateway()
    ctx = context or _make_mock_context()
    fm = FeedManager(gateway=gw, context=ctx)
    return fm, gw, ctx


async def _subscribe_one(
    fm: FeedManager,
    *,
    contract: Any | None = None,
    consumer_name: str = "strategy_a",
    timeframe: str = "5 mins",
    min_warmup_bars: int = 50,
) -> tuple[Any, asyncio.Queue[dict[str, Any]]]:
    """Subscribe a single consumer and return (contract, queue)."""
    c = contract or _make_contract()
    q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)

    # Patch _request_contract_details to return quickly
    # Patch asyncio.create_task to avoid starting real staleness loop
    with (
        patch.object(fm, "_request_contract_details", new_callable=AsyncMock, return_value=None),
        patch("src.data.live.feed_manager.asyncio.create_task") as mock_task,
    ):
        mock_task.side_effect = _noop_create_task
        await fm.subscribe(c, consumer_name, q, timeframe, min_warmup_bars)

    return c, q


# ══════════════════════════════════════════════════════════════════════════════
# Task 8.5: Subscription lifecycle and reference counting
# ══════════════════════════════════════════════════════════════════════════════


class TestSubscribeFirstConsumer:
    """First subscription for a conId creates feed infrastructure."""

    def test_reqmktdata_called_once(self) -> None:
        """reqMktData called once on gateway for first subscriber."""

        async def _run() -> None:
            fm, gw, _ = _make_feed_manager()
            await _subscribe_one(fm)
            gw.request_market_data.assert_awaited_once()

        asyncio.run(_run())

    def test_subscription_record_created(self) -> None:
        """Internal subscription record exists after first subscribe."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract, _ = await _subscribe_one(fm)
            con_id = contract.conId
            assert con_id in fm._subscriptions
            assert fm._subscriptions[con_id].ref_count == 1

        asyncio.run(_run())

    def test_consumer_queue_registered(self) -> None:
        """Consumer queue is in the subscription's consumers dict."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract, queue = await _subscribe_one(fm, consumer_name="strat_a", timeframe="5 mins")
            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            assert "5 mins" in sub.consumers
            assert len(sub.consumers["5 mins"]) == 1
            assert sub.consumers["5 mins"][0][0] == "strat_a"
            assert sub.consumers["5 mins"][0][1] is queue

        asyncio.run(_run())


class TestSubscribeSecondConsumerSameContract:
    """Second subscriber to same conId reuses feed, no duplicate reqMktData."""

    def test_no_second_reqmktdata(self) -> None:
        """NO second reqMktData call for same conId."""

        async def _run() -> None:
            fm, gw, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")
            await _subscribe_one(fm, contract=contract, consumer_name="strat_b")
            # Only one call despite two subscribes
            gw.request_market_data.assert_awaited_once()

        asyncio.run(_run())

    def test_ref_count_incremented(self) -> None:
        """ref_count = 2 after two subscribes."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")
            await _subscribe_one(fm, contract=contract, consumer_name="strat_b")
            con_id = contract.conId
            assert fm._subscriptions[con_id].ref_count == 2

        asyncio.run(_run())

    def test_both_queues_in_fanout(self) -> None:
        """Both consumer queues present in the fan-out list."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            _, q1 = await _subscribe_one(fm, contract=contract, consumer_name="strat_a")
            _, q2 = await _subscribe_one(fm, contract=contract, consumer_name="strat_b")
            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            names = [name for name, _ in sub.consumers["5 mins"]]
            assert "strat_a" in names
            assert "strat_b" in names

        asyncio.run(_run())


class TestUnsubscribeOneConsumer:
    """Unsubscribe one consumer: ref_count decrements, remaining consumer active."""

    def test_ref_count_decrements(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")
            await _subscribe_one(fm, contract=contract, consumer_name="strat_b")

            await fm.unsubscribe(contract, "strat_a", "5 mins")

            con_id = contract.conId
            assert fm._subscriptions[con_id].ref_count == 1

        asyncio.run(_run())

    def test_remaining_consumer_still_registered(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")
            await _subscribe_one(fm, contract=contract, consumer_name="strat_b")

            await fm.unsubscribe(contract, "strat_a", "5 mins")

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            names = [name for name, _ in sub.consumers["5 mins"]]
            assert "strat_b" in names
            assert "strat_a" not in names

        asyncio.run(_run())


class TestUnsubscribeLastConsumer:
    """Unsubscribe last consumer: cancelMktData called, state evicted."""

    def test_cancel_mkt_data_called(self) -> None:
        async def _run() -> None:
            fm, gw, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")

            await fm.unsubscribe(contract, "strat_a", "5 mins")

            gw.cancel_market_data.assert_awaited_once()

        asyncio.run(_run())

    def test_subscription_evicted(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, consumer_name="strat_a")

            await fm.unsubscribe(contract, "strat_a", "5 mins")

            assert contract.conId not in fm._subscriptions

        asyncio.run(_run())


class TestFeedCapacity:
    """100-feed cap enforcement via FeedCapacityError."""

    def test_100_feeds_succeeds(self) -> None:
        """Subscribe 100 distinct contracts succeeds."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            for i in range(100):
                contract = _make_contract(con_id=i, symbol=f"SYM{i}")
                await _subscribe_one(fm, contract=contract, consumer_name=f"strat_{i}")
            assert len(fm._subscriptions) == 100

        asyncio.run(_run())

    def test_101st_raises_feed_capacity_error(self) -> None:
        """101st distinct contract raises FeedCapacityError."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            for i in range(100):
                contract = _make_contract(con_id=i, symbol=f"SYM{i}")
                await _subscribe_one(fm, contract=contract, consumer_name=f"strat_{i}")

            contract_101 = _make_contract(con_id=999, symbol="OVERFLOW")
            with pytest.raises(FeedCapacityError) as exc_info:
                await _subscribe_one(fm, contract=contract_101, consumer_name="strat_overflow")

            assert exc_info.value.con_id == 999
            assert exc_info.value.symbol == "OVERFLOW"
            assert exc_info.value.current_count == 100

        asyncio.run(_run())

    def test_feed_capacity_error_attributes(self) -> None:
        """FeedCapacityError has con_id, symbol, current_count."""
        err = FeedCapacityError(con_id=42, symbol="TEST", current_count=100)
        assert err.con_id == 42
        assert err.symbol == "TEST"
        assert err.current_count == 100
        assert "CT-04" in str(err)


class TestReconnectionComplete:
    """reconnection_complete event: clear pause, trigger gap-fill, subscription count mismatch."""

    def test_subscription_count_mismatch_logs_critical(self, caplog: pytest.LogCaptureFixture) -> None:
        """Mismatch between resubscribed_count and active subs → CRITICAL log."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            event = {"type": "reconnection_complete", "timestamp": datetime.now(tz=UTC), "resubscribed_count": 0}

            with (
                caplog.at_level(logging.CRITICAL),
                patch.object(
                    fm._gap_fill, "fill_gaps", new_callable=AsyncMock, return_value=MagicMock(failed_contracts=[])
                ),
            ):
                await fm._handle_reconnection_complete(event)

            assert "mismatch" in caplog.text.lower()

        asyncio.run(_run())


class TestConnectionClosed:
    """connection_closed event: all feeds paused, subscription records retained."""

    def test_all_feeds_marked_stale_and_paused(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            fm._handle_connection_closed({"type": "connection_closed", "timestamp": datetime.now(tz=UTC)})

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            assert sub.is_paused is True
            assert sub.is_stale is True

        asyncio.run(_run())

    def test_subscription_records_retained(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            fm._handle_connection_closed({"type": "connection_closed", "timestamp": datetime.now(tz=UTC)})

            assert contract.conId in fm._subscriptions

        asyncio.run(_run())


class TestContractDetailsCaching:
    """Second subscribe for same contract does NOT re-request details."""

    def test_contract_details_not_re_requested(self) -> None:
        async def _run() -> None:
            fm, gw, _ = _make_feed_manager()
            contract = _make_contract()

            # First subscribe — will call _request_contract_details
            details_call_count = 0

            async def counting_request(c: Any) -> dict[str, Any] | None:
                nonlocal details_call_count
                details_call_count += 1
                return {"conId": c.conId, "tradingHours": "", "timeZoneId": ""}

            with (
                patch.object(fm, "_request_contract_details", side_effect=counting_request),
                patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task),
            ):
                q1: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
                await fm.subscribe(contract, "strat_a", q1, "5 mins", 50)

                # Second subscribe — details should be cached
                q2: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1000)
                await fm.subscribe(contract, "strat_b", q2, "5 mins", 50)

            assert details_call_count == 1

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Task 8.6: Bar delivery, contiguity, and rolling windows
# ══════════════════════════════════════════════════════════════════════════════


class TestBarDelivery:
    """Completed bars delivered to correct consumer queues."""

    def test_base_bar_delivered_to_consumer(self) -> None:
        """Completed base bar appended to rolling window and delivered to queue."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            _, queue = await _subscribe_one(fm, contract=contract)

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": contract.conId,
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

            fm._on_base_bar_completed(contract.conId, bar)

            assert not queue.empty()
            delivered = queue.get_nowait()
            assert delivered["timeframe"] == "5 mins"
            assert delivered["close"] == 102.0

        asyncio.run(_run())

    def test_bar_not_delivered_when_stale(self) -> None:
        """Bars NOT delivered when feed is stale."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            _, queue = await _subscribe_one(fm, contract=contract)

            # Mark feed as stale
            sub = fm._subscriptions[contract.conId]
            sub.is_stale = True

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": contract.conId,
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

            fm._on_base_bar_completed(contract.conId, bar)

            assert queue.empty()

        asyncio.run(_run())


class TestQueueFull:
    """Consumer queue full: bar dropped, WARNING logged, others unaffected."""

    def test_queue_full_drops_bar(self, caplog: pytest.LogCaptureFixture) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()

            # Create a queue with maxsize=1 and fill it
            tiny_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=1)
            tiny_queue.put_nowait({"dummy": True})

            with (
                patch.object(fm, "_request_contract_details", new_callable=AsyncMock, return_value=None),
                patch("src.data.live.feed_manager.asyncio.create_task", side_effect=_noop_create_task),
            ):
                await fm.subscribe(contract, "strat_a", tiny_queue, "5 mins", 50)

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": contract.conId,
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

            with caplog.at_level(logging.WARNING):
                fm._on_base_bar_completed(contract.conId, bar)

            assert "queue full" in caplog.text.lower()

        asyncio.run(_run())


class TestRollingWindow:
    """Rolling window tracks bars with correct depth."""

    def test_window_depth(self) -> None:
        """After max_warmup + 50 + 1 bars, window length = max_warmup + 50."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract, min_warmup_bars=10)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            # max_warmup = 10 + 50 = 60
            expected_depth = 60

            for i in range(expected_depth + 5):
                bar: dict[str, Any] = {
                    "type": "bar",
                    "con_id": con_id,
                    "symbol": "AAPL",
                    "timeframe": "",
                    "timestamp": datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC) + timedelta(minutes=i * 5),
                    "open": 100.0 + i,
                    "high": 105.0 + i,
                    "low": 95.0 + i,
                    "close": 102.0 + i,
                    "volume": 1000.0,
                    "synthetic": False,
                }
                fm._on_base_bar_completed(con_id, bar)

            window = sub.bar_windows["5 mins"]
            assert len(window) == expected_depth

        asyncio.run(_run())


class TestGetBarWindow:
    """get_bar_window returns DataFrame with UTC DatetimeIndex."""

    def test_returns_dataframe_with_correct_columns(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": contract.conId,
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
            fm._on_base_bar_completed(contract.conId, bar)

            df = fm.get_bar_window(contract.conId, "5 mins")

            assert len(df) == 1
            assert list(df.columns) == ["open", "high", "low", "close", "volume", "synthetic"]
            assert df.index.tz is not None  # UTC-aware

        asyncio.run(_run())

    def test_caching_dirty_flag(self) -> None:
        """DataFrame rebuilt only when dirty flag is set."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            bar: dict[str, Any] = {
                "type": "bar",
                "con_id": contract.conId,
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
            fm._on_base_bar_completed(contract.conId, bar)

            df1 = fm.get_bar_window(contract.conId, "5 mins")
            df2 = fm.get_bar_window(contract.conId, "5 mins")

            # Second call returns cached (same object)
            assert df1 is df2

        asyncio.run(_run())

    def test_empty_window_returns_empty_df(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            df = fm.get_bar_window(999, "5 mins")
            assert len(df) == 0

        asyncio.run(_run())


# ══════════════════════════════════════════════════════════════════════════════
# Task 8.7: Staleness, last-price cache, RTH
# ══════════════════════════════════════════════════════════════════════════════


class TestLastPriceCache:
    """Last-price cache tracks most recent LAST tick."""

    def test_get_last_price_returns_latest(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            sub.last_tick_price = 150.50
            sub.last_tick_time = datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)

            assert fm.get_last_price(con_id) == 150.50
            assert fm.get_last_price_time(con_id) == datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC)

        asyncio.run(_run())

    def test_get_last_price_returns_none_for_unknown(self) -> None:
        fm, _, _ = _make_feed_manager()
        assert fm.get_last_price(999) is None
        assert fm.get_last_price_time(999) is None

    def test_last_price_evicted_on_full_unsubscribe(self) -> None:
        """After full unsubscribe, get_last_price returns None."""

        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            fm._subscriptions[con_id].last_tick_price = 150.0

            await fm.unsubscribe(contract, "strategy_a", "5 mins")

            assert fm.get_last_price(con_id) is None
            assert fm.get_last_price_time(con_id) is None

        asyncio.run(_run())


class TestTickRouting:
    """tick_price and tick_size routed to correct accumulator by req_id."""

    def test_tick_price_updates_last_price(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            req_id = sub.req_id

            event: dict[str, Any] = {
                "type": "tick_price",
                "req_id": req_id,
                "tick_type": 4,  # LAST
                "price": 155.0,
                "timestamp": datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
            }

            fm._handle_tick_price(event)

            assert sub.last_tick_price == 155.0
            assert sub.is_stale is False

        asyncio.run(_run())

    def test_tick_price_ignored_when_paused(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            sub.is_paused = True

            event: dict[str, Any] = {
                "type": "tick_price",
                "req_id": sub.req_id,
                "tick_type": 4,
                "price": 155.0,
                "timestamp": datetime(2024, 6, 15, 14, 0, 0, tzinfo=UTC),
            }

            fm._handle_tick_price(event)

            assert sub.last_tick_price is None

        asyncio.run(_run())


class TestRTHDetermination:
    """_is_within_rth checks against cached sessions."""

    def test_within_rth_returns_true(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            # Set RTH to 14:00-20:00 UTC today
            today = datetime.now(tz=UTC).date()
            sub.rth_sessions = [
                (
                    datetime(today.year, today.month, today.day, 14, 0, tzinfo=UTC),
                    datetime(today.year, today.month, today.day, 20, 0, tzinfo=UTC),
                ),
            ]

            utc_now = datetime(today.year, today.month, today.day, 15, 0, tzinfo=UTC)
            assert fm._is_within_rth(con_id, utc_now) is True

        asyncio.run(_run())

    def test_outside_rth_returns_false(self) -> None:
        async def _run() -> None:
            fm, _, _ = _make_feed_manager()
            contract = _make_contract()
            await _subscribe_one(fm, contract=contract)

            con_id = contract.conId
            sub = fm._subscriptions[con_id]
            today = datetime.now(tz=UTC).date()
            sub.rth_sessions = [
                (
                    datetime(today.year, today.month, today.day, 14, 0, tzinfo=UTC),
                    datetime(today.year, today.month, today.day, 20, 0, tzinfo=UTC),
                ),
            ]

            utc_now = datetime(today.year, today.month, today.day, 10, 0, tzinfo=UTC)
            assert fm._is_within_rth(con_id, utc_now) is False

        asyncio.run(_run())

    def test_unknown_con_id_returns_false(self) -> None:
        fm, _, _ = _make_feed_manager()
        assert fm._is_within_rth(999, datetime.now(tz=UTC)) is False


class TestContractDetailsFallback:
    """Contract details timeout → fall back to US equity RTH defaults."""

    def test_fallback_rth_sessions_generated(self) -> None:
        """When no contract details cached, default RTH sessions are used."""
        fm, _, _ = _make_feed_manager()
        sessions = fm._default_rth_sessions()

        assert len(sessions) == 1
        start, end = sessions[0]
        assert start.tzinfo is not None
        assert end.tzinfo is not None
        assert start < end
