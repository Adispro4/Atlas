# Feature: universe-live-execution-path
# Tasks 7.1-7.3: Unit tests for EODRefreshTask
"""Unit tests for ``EODRefreshTask``.

All async tests use the ``asyncio.run()`` wrapper pattern (no pytest-asyncio).
Mock gateway with ``MagicMock`` where ``request_historical_data`` is
``AsyncMock``, and ``register_consumer`` / ``deregister_consumer`` are regular
``MagicMock``.

Requirements traced: Req 10.1-10.15.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pandas as pd

from src.execution.universe.universe_scheduler import EODRefreshTask


# ── Constants ────────────────────────────────────────────────────────────────

_US_EASTERN = ZoneInfo("US/Eastern")


# ── Helpers ──────────────────────────────────────────────────────────────────


def _make_config(
    *,
    universe_strategies: list[str] | None = None,
    eod_refresh_enabled: bool = True,
    eod_refresh_time_et: str = "16:30",
    eod_refresh_retry_enabled: bool = False,
    eod_refresh_retry_time_et: str = "08:00",
) -> MagicMock:
    """Build a mock SystemConfig with ExecutionConfig."""
    cfg = MagicMock()
    cfg.execution.universe_strategies = universe_strategies or []
    cfg.execution.eod_refresh_enabled = eod_refresh_enabled
    cfg.execution.eod_refresh_time_et = eod_refresh_time_et
    cfg.execution.eod_refresh_retry_enabled = eod_refresh_retry_enabled
    cfg.execution.eod_refresh_retry_time_et = eod_refresh_retry_time_et
    return cfg


def _make_context(
    config: MagicMock | None = None,
    start_req_id: int = 5000,
) -> MagicMock:
    """Build a mock LiveContext."""
    ctx = MagicMock()
    ctx.config = config or _make_config()

    counter = {"val": start_req_id}

    def _next() -> int:
        v = counter["val"]
        counter["val"] += 1
        return v

    ctx.request_id_dispenser.next = _next
    return ctx


def _make_gateway() -> MagicMock:
    """Build a mock gateway with sync/async stubs."""
    gw = MagicMock()
    gw.request_historical_data = AsyncMock()
    gw.register_consumer = MagicMock()
    gw.deregister_consumer = MagicMock()
    return gw


def _make_parquet_store() -> MagicMock:
    """Build a mock ParquetStore."""
    ps = MagicMock()
    ps.write = MagicMock(return_value=MagicMock())  # returns a Path
    ps.read = MagicMock(return_value=None)
    return ps


def _make_task(
    config: MagicMock | None = None,
    gateway: MagicMock | None = None,
    parquet_store: MagicMock | None = None,
    kill_switch: asyncio.Event | None = None,
    rebalance_lock: asyncio.Lock | None = None,
    start_req_id: int = 5000,
) -> EODRefreshTask:
    """Build an EODRefreshTask with sensible mock defaults."""
    return EODRefreshTask(
        context=_make_context(config=config, start_req_id=start_req_id),
        gateway=gateway or _make_gateway(),
        parquet_store=parquet_store or _make_parquet_store(),
        kill_switch_event=kill_switch or asyncio.Event(),
        rebalance_lock=rebalance_lock or asyncio.Lock(),
    )


def _hist_data_event(req_id: int, bar: dict[str, Any]) -> dict[str, Any]:
    """Build a historical_data event dict."""
    return {"type": "historical_data", "req_id": req_id, "bar": bar}


def _hist_end_event(req_id: int) -> dict[str, Any]:
    """Build a historical_data_end event dict."""
    return {"type": "historical_data_end", "req_id": req_id, "start": "", "end": ""}


def _error_event(req_id: int, error_code: int, error_string: str = "test error") -> dict[str, Any]:
    """Build an error event dict."""
    return {"type": "error", "req_id": req_id, "error_code": error_code, "error_string": error_string}


def _valid_bar(date_epoch: int = 1704067200) -> dict[str, Any]:
    """Build a valid bar dict. Default date is 2024-01-01 00:00:00 UTC."""
    return {
        "date": str(date_epoch),
        "open": 150.0,
        "high": 155.0,
        "low": 148.0,
        "close": 153.0,
        "volume": 10000.0,
        "wap": 151.5,
        "bar_count": 1000,
    }


async def _feed_events(
    task: EODRefreshTask,
    events_by_req_id: dict[int, list[dict[str, Any]]],
) -> None:
    """Background feeder that pushes events into the consumer queue.

    Captures the queue from gateway.register_consumer side_effect.
    """
    # Give the main coroutine time to register the consumer and issue requests.
    await asyncio.sleep(0.05)
    # Find the queue from the captured register_consumer call.
    reg_calls = task._gateway.register_consumer.call_args_list
    if not reg_calls:
        return
    captured_queue: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]

    for req_id in sorted(events_by_req_id):
        for event in events_by_req_id[req_id]:
            await captured_queue.put(event)
            await asyncio.sleep(0.01)


# ── Tests ────────────────────────────────────────────────────────────────────


class TestEODRefreshPrimaryLoop:
    """Test 1: primary refresh — 2 symbols, both succeed."""

    def test_primary_refresh_two_symbols(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            cfg = _make_config(universe_strategies=["test_strat"])
            task = _make_task(config=cfg, gateway=gw, parquet_store=ps)

            # Make _get_universe_symbols return known symbols.
            task._get_universe_symbols = MagicMock(return_value=["AAPL", "MSFT"])

            # Build event sequences per req_id.
            events: dict[int, list[dict[str, Any]]] = {
                5000: [_hist_data_event(5000, _valid_bar(1704067200)), _hist_end_event(5000)],
                5001: [_hist_data_event(5001, _valid_bar(1704067200)), _hist_end_event(5001)],
            }

            feeder = asyncio.create_task(_feed_events(task, events))
            shutdown = asyncio.Event()
            success, total = await task._refresh_symbols(["AAPL", "MSFT"], "STK", shutdown)
            await feeder

            assert success == 2
            assert total == 2
            assert ps.write.call_count == 2
            gw.deregister_consumer.assert_called_once_with("eod_refresh")

        asyncio.run(_run())


class TestEODRefreshPacing:
    """Test 2: verify asyncio.sleep(11) called between requests."""

    def test_pacing_between_symbols(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            events: dict[int, list[dict[str, Any]]] = {
                5000: [_hist_data_event(5000, _valid_bar()), _hist_end_event(5000)],
                5001: [_hist_data_event(5001, _valid_bar()), _hist_end_event(5001)],
            }

            sleep_calls: list[float] = []
            original_sleep = asyncio.sleep

            async def _mock_sleep(seconds: float) -> None:
                sleep_calls.append(seconds)
                await original_sleep(0)  # don't actually wait

            feeder = asyncio.create_task(_feed_events(task, events))
            shutdown = asyncio.Event()

            with patch("src.execution.universe.universe_scheduler.asyncio.sleep", side_effect=_mock_sleep):
                await task._refresh_symbols(["AAPL", "MSFT"], "STK", shutdown)

            await feeder

            # 11-second pacing sleep should appear between the two symbols.
            assert 11 in sleep_calls

        asyncio.run(_run())


class TestEODRefreshError162:
    """Test 3: error 162 — wait 60s, retry once, then skip."""

    def test_pacing_error_retry_once(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            # First attempt: error 162. Second attempt: success.

            async def _feed_162_then_success() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]

                # First request (req_id=5000): error 162
                await q.put(_error_event(5000, 162, "pacing violation"))
                await asyncio.sleep(0.05)
                # After retry (req_id=5001): success
                await q.put(_hist_data_event(5001, _valid_bar()))
                await q.put(_hist_end_event(5001))

            feeder = asyncio.create_task(_feed_162_then_success())
            shutdown = asyncio.Event()

            sleep_calls: list[float] = []
            original_sleep = asyncio.sleep

            async def _mock_sleep(seconds: float) -> None:
                sleep_calls.append(seconds)
                await original_sleep(0)

            with patch("src.execution.universe.universe_scheduler.asyncio.sleep", side_effect=_mock_sleep):
                success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)

            await feeder

            assert success == 1
            assert total == 1
            # Should have waited 60s for pacing retry.
            assert 60 in sleep_calls

        asyncio.run(_run())

    def test_pacing_error_skip_after_max_retries(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            async def _feed_162_twice() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]

                # Both attempts: error 162
                await q.put(_error_event(5000, 162))
                await asyncio.sleep(0.05)
                await q.put(_error_event(5001, 162))

            feeder = asyncio.create_task(_feed_162_twice())
            shutdown = asyncio.Event()

            with patch("src.execution.universe.universe_scheduler.asyncio.sleep", new_callable=AsyncMock):
                success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)

            await feeder

            assert success == 0
            assert total == 1

        asyncio.run(_run())


class TestEODRefreshError321:
    """Test 4: error 321 — retry up to 3 times."""

    def test_validation_error_retry_success(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            async def _feed_321_then_success() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]

                # First attempt: error 321
                await q.put(_error_event(5000, 321))
                await asyncio.sleep(0.05)
                # Second attempt: success
                await q.put(_hist_data_event(5001, _valid_bar()))
                await q.put(_hist_end_event(5001))

            feeder = asyncio.create_task(_feed_321_then_success())
            shutdown = asyncio.Event()

            with patch("src.execution.universe.universe_scheduler.asyncio.sleep", new_callable=AsyncMock):
                success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)

            await feeder

            assert success == 1
            assert total == 1

        asyncio.run(_run())


class TestEODRefreshError366:
    """Test 5: error 366 — skip with INFO (no data found)."""

    def test_no_data_skip(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            async def _feed_366() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]
                await q.put(_error_event(5000, 366, "No data of type TRADES"))

            feeder = asyncio.create_task(_feed_366())
            shutdown = asyncio.Event()

            success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)
            await feeder

            assert success == 0
            assert total == 1
            # ParquetStore.write should NOT have been called.
            ps.write.assert_not_called()

        asyncio.run(_run())


class TestEODRefreshError354:
    """Test 6: error 354 — permanent skip (not subscribed)."""

    def test_not_subscribed_permanent_skip(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            async def _feed_354() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]
                await q.put(_error_event(5000, 354, "Not subscribed"))

            feeder = asyncio.create_task(_feed_354())
            shutdown = asyncio.Event()

            success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)
            await feeder

            assert success == 0
            assert total == 1
            ps.write.assert_not_called()

        asyncio.run(_run())


class TestEODRefreshBarValidation:
    """Test 7: invalid bar discarded (not written to ParquetStore)."""

    def test_invalid_bar_skipped(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            # Bar with negative price — should fail validation.
            bad_bar = {
                "date": "1704067200",
                "open": -1.0,
                "high": 155.0,
                "low": 148.0,
                "close": 153.0,
                "volume": 10000.0,
                "wap": 151.5,
                "bar_count": 1000,
            }

            async def _feed_bad_bar() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]
                await q.put(_hist_data_event(5000, bad_bar))
                await q.put(_hist_end_event(5000))

            feeder = asyncio.create_task(_feed_bad_bar())
            shutdown = asyncio.Event()

            success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)
            await feeder

            assert success == 0
            assert total == 1
            ps.write.assert_not_called()

        asyncio.run(_run())


class TestEODRefreshDisconnect:
    """Test 8: gateway disconnect aborts remaining symbols."""

    def test_disconnect_aborts(self) -> None:
        async def _run() -> None:
            from src.core.errors import IBKRConnectionError

            gw = _make_gateway()
            ps = _make_parquet_store()
            task = _make_task(gateway=gw, parquet_store=ps)

            # First call succeeds, second raises disconnect.
            call_idx = {"val": 0}

            async def _request_with_disconnect(*args: Any, **kwargs: Any) -> None:
                idx = call_idx["val"]
                call_idx["val"] += 1
                if idx >= 1:
                    raise IBKRConnectionError(message="Connection lost")

            gw.request_historical_data = AsyncMock(side_effect=_request_with_disconnect)

            # Feed success for first symbol.
            async def _feed_first() -> None:
                await asyncio.sleep(0.05)
                reg_calls = task._gateway.register_consumer.call_args_list
                if not reg_calls:
                    return
                q: asyncio.Queue[dict[str, Any]] = reg_calls[0].args[1]
                await q.put(_hist_data_event(5000, _valid_bar()))
                await q.put(_hist_end_event(5000))

            feeder = asyncio.create_task(_feed_first())
            shutdown = asyncio.Event()

            with patch("src.execution.universe.universe_scheduler.asyncio.sleep", new_callable=AsyncMock):
                success, total = await task._refresh_symbols(["AAPL", "MSFT", "GOOG"], "STK", shutdown)

            await feeder

            # First succeeded, then disconnect aborted the rest.
            assert success == 1
            assert total == 3
            gw.deregister_consumer.assert_called_once()

        asyncio.run(_run())


class TestEODRefreshWeekendSkip:
    """Test 9: Saturday/Sunday advance to Monday."""

    def test_saturday_to_monday(self) -> None:
        # Saturday 2024-01-06 16:30 ET → should advance to Monday 2024-01-08
        task = _make_task()
        sat_utc = datetime(2024, 1, 6, 21, 30, tzinfo=UTC)  # Sat 16:30 ET = 21:30 UTC
        wake = task._compute_wake_utc("16:30", sat_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Monday
        assert wake_et.hour == 16
        assert wake_et.minute == 30

    def test_sunday_to_monday(self) -> None:
        task = _make_task()
        sun_utc = datetime(2024, 1, 7, 21, 30, tzinfo=UTC)  # Sun 16:30 ET = 21:30 UTC
        wake = task._compute_wake_utc("16:30", sun_utc)
        wake_et = wake.astimezone(_US_EASTERN)
        assert wake_et.weekday() == 0  # Monday
        assert wake_et.hour == 16
        assert wake_et.minute == 30


class TestEODRefreshLockTimeout:
    """Test 10: 30-min lock timeout → skip refresh."""

    def test_lock_timeout_skips(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            lock = asyncio.Lock()
            task = _make_task(gateway=gw, parquet_store=ps, rebalance_lock=lock)

            # Pre-acquire the lock so the task can't get it.
            await lock.acquire()

            # Override the timeout to a very short value for the test.
            task._LOCK_TIMEOUT = 0.1

            shutdown = asyncio.Event()
            success, total = await task._locked_refresh(["AAPL"], "STK", shutdown)

            # Should have timed out and returned zeros.
            assert success == 0
            assert total == 1
            gw.request_historical_data.assert_not_awaited()

            lock.release()

        asyncio.run(_run())


class TestEODRefreshRetryPass:
    """Test 11: retry pass only retries stale symbols."""

    def test_retry_only_stale(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            cfg = _make_config(eod_refresh_retry_enabled=True)
            task = _make_task(config=cfg, gateway=gw, parquet_store=ps)

            # AAPL is fresh, MSFT is stale.
            today = datetime.now(_US_EASTERN)
            prev_day = EODRefreshTask._compute_previous_trading_day(today)

            def _mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
                if symbol == "AAPL":
                    # Fresh: has bar for the previous trading day.
                    idx = pd.DatetimeIndex([prev_day.replace(tzinfo=UTC)], name="timestamp")
                    return pd.DataFrame(
                        {"open": [150.0], "high": [155.0], "low": [148.0], "close": [153.0], "volume": [1000.0]},
                        index=idx,
                    )
                return None  # MSFT has no data — stale

            ps.read = MagicMock(side_effect=_mock_read)

            # _is_symbol_fresh uses the parquet_store.read mock above.
            assert task._is_symbol_fresh("AAPL", "STK", prev_day)
            assert not task._is_symbol_fresh("MSFT", "STK", prev_day)

            # Now test _locked_refresh is called only with stale symbols.
            refresh_calls: list[list[str]] = []

            async def _mock_locked(symbols: list[str], sec_type: str, shutdown: asyncio.Event) -> tuple[int, int]:
                refresh_calls.append(symbols)
                return len(symbols), len(symbols)

            task._locked_refresh = _mock_locked  # type: ignore[assignment]
            task._compute_wake_utc = MagicMock(return_value=datetime.now(UTC) - timedelta(seconds=1))
            task._sleep_until = AsyncMock(return_value=True)

            shutdown = asyncio.Event()
            await task._run_retry_pass(["AAPL", "MSFT"], "STK", shutdown)

            # Only MSFT should have been retried.
            assert len(refresh_calls) == 1
            assert refresh_calls[0] == ["MSFT"]

        asyncio.run(_run())


class TestEODRefreshRetryAllFresh:
    """Test 12: retry skipped when all symbols are fresh."""

    def test_all_fresh_skip_retry(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            cfg = _make_config(eod_refresh_retry_enabled=True)
            task = _make_task(config=cfg, gateway=gw, parquet_store=ps)

            today = datetime.now(_US_EASTERN)
            prev_day = EODRefreshTask._compute_previous_trading_day(today)

            # Both symbols are fresh.
            def _mock_read(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame:
                idx = pd.DatetimeIndex([prev_day.replace(tzinfo=UTC)], name="timestamp")
                return pd.DataFrame(
                    {"open": [150.0], "high": [155.0], "low": [148.0], "close": [153.0], "volume": [1000.0]},
                    index=idx,
                )

            ps.read = MagicMock(side_effect=_mock_read)

            refresh_calls: list[list[str]] = []

            async def _mock_locked(symbols: list[str], sec_type: str, shutdown: asyncio.Event) -> tuple[int, int]:
                refresh_calls.append(symbols)
                return len(symbols), len(symbols)

            task._locked_refresh = _mock_locked  # type: ignore[assignment]
            task._compute_wake_utc = MagicMock(return_value=datetime.now(UTC) - timedelta(seconds=1))
            task._sleep_until = AsyncMock(return_value=True)

            shutdown = asyncio.Event()
            await task._run_retry_pass(["AAPL", "MSFT"], "STK", shutdown)

            # No refresh should have been called — all fresh.
            assert len(refresh_calls) == 0

        asyncio.run(_run())


class TestEODRefreshNoStrategies:
    """Test 13: no universe strategies configured → skip with INFO."""

    def test_no_strategies_skip(self) -> None:
        async def _run() -> None:
            cfg = _make_config(universe_strategies=[])
            task = _make_task(config=cfg)

            # _get_universe_symbols returns empty list when no strategies.
            task._get_universe_symbols = MagicMock(return_value=[])

            shutdown = asyncio.Event()

            # _sleep_until returns True on first call then sets shutdown.
            call_count = {"val": 0}

            async def _sleep_until_then_shutdown(target: Any, sd: asyncio.Event) -> bool:
                call_count["val"] += 1
                if call_count["val"] > 1:
                    shutdown.set()
                    return False
                return True

            task._sleep_until = _sleep_until_then_shutdown  # type: ignore[assignment]
            task._compute_wake_utc = MagicMock(return_value=datetime.now(UTC) - timedelta(seconds=1))

            await task.run(shutdown)

            # Should NOT have called request_historical_data — no symbols.
            task._gateway.request_historical_data.assert_not_awaited()

        asyncio.run(_run())


class TestEODRefreshConsumerDeregistered:
    """Test 14: consumer always deregistered, even on abort."""

    def test_deregister_on_kill_switch(self) -> None:
        async def _run() -> None:
            gw = _make_gateway()
            ps = _make_parquet_store()
            ks = asyncio.Event()
            ks.set()  # Pre-set kill switch.
            task = _make_task(gateway=gw, parquet_store=ps, kill_switch=ks)

            shutdown = asyncio.Event()
            success, total = await task._refresh_symbols(["AAPL"], "STK", shutdown)

            assert success == 0
            assert total == 1
            gw.deregister_consumer.assert_called_once_with("eod_refresh")

        asyncio.run(_run())


class TestEODRefreshPreviousTradingDay:
    """Test 15: _compute_previous_trading_day correctness."""

    def test_monday_returns_friday(self) -> None:
        # Monday 2024-01-08 → Friday 2024-01-05
        mon = datetime(2024, 1, 8, 10, 0, tzinfo=UTC)
        result = EODRefreshTask._compute_previous_trading_day(mon)
        assert result.weekday() == 4  # Friday
        assert result.day == 5

    def test_saturday_returns_friday(self) -> None:
        sat = datetime(2024, 1, 6, 10, 0, tzinfo=UTC)
        result = EODRefreshTask._compute_previous_trading_day(sat)
        assert result.weekday() == 4  # Friday
        assert result.day == 5

    def test_sunday_returns_friday(self) -> None:
        sun = datetime(2024, 1, 7, 10, 0, tzinfo=UTC)
        result = EODRefreshTask._compute_previous_trading_day(sun)
        assert result.weekday() == 4  # Friday
        assert result.day == 5

    def test_wednesday_returns_tuesday(self) -> None:
        wed = datetime(2024, 1, 10, 10, 0, tzinfo=UTC)
        result = EODRefreshTask._compute_previous_trading_day(wed)
        assert result.weekday() == 1  # Tuesday
        assert result.day == 9


class TestEODRefreshFreshness:
    """Test 16: _is_symbol_fresh checks latest bar date."""

    def test_fresh_symbol(self) -> None:
        ps = _make_parquet_store()
        task = _make_task(parquet_store=ps)

        trading_date = datetime(2024, 1, 5, 0, 0, tzinfo=UTC)
        idx = pd.DatetimeIndex([trading_date], name="timestamp")
        df = pd.DataFrame(
            {"open": [150.0], "high": [155.0], "low": [148.0], "close": [153.0], "volume": [1000.0]},
            index=idx,
        )
        ps.read = MagicMock(return_value=df)

        assert task._is_symbol_fresh("AAPL", "STK", trading_date)

    def test_stale_symbol(self) -> None:
        ps = _make_parquet_store()
        task = _make_task(parquet_store=ps)

        old_date = datetime(2024, 1, 3, 0, 0, tzinfo=UTC)
        idx = pd.DatetimeIndex([old_date], name="timestamp")
        df = pd.DataFrame(
            {"open": [150.0], "high": [155.0], "low": [148.0], "close": [153.0], "volume": [1000.0]},
            index=idx,
        )
        ps.read = MagicMock(return_value=df)

        trading_date = datetime(2024, 1, 5, 0, 0, tzinfo=UTC)
        assert not task._is_symbol_fresh("AAPL", "STK", trading_date)

    def test_no_data_is_stale(self) -> None:
        ps = _make_parquet_store()
        task = _make_task(parquet_store=ps)
        ps.read = MagicMock(return_value=None)

        trading_date = datetime(2024, 1, 5, 0, 0, tzinfo=UTC)
        assert not task._is_symbol_fresh("AAPL", "STK", trading_date)
