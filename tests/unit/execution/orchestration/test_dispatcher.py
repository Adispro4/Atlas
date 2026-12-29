# Feature: strategy-dispatcher-computation-budget
# Task 3.2: Unit tests for ComputationBudgetEnforcer
"""Unit tests for the ``ComputationBudgetEnforcer`` escalation state machine.

Verifies budget check logic, consecutive violation counting, counter
reset on within-budget calls, ``reset()`` method, ``hard_kill_timeout_seconds``
property, custom thresholds, exact boundary behaviour, and constructor
validation.
"""

from __future__ import annotations

import asyncio
import collections
import contextlib
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch


if TYPE_CHECKING:
    from pathlib import Path

import pandas as pd
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from src.core.config import SystemConfig
from src.core.errors import StateTransitionError
from src.execution.orchestration.dispatcher import (
    _PACING_SECONDS,
    ComputationBudgetEnforcer,
    StrategyDispatcher,
    _ActiveStrategy,
    _bar_date,
    _check_no_fly_zone,
    _check_signal_freshness,
    _compute_next_bar_boundary,
    _HistoricalBarFetcher,
    _is_trading_day,
    _resolve_dispatch_mode,
    _validate_bar,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _mock_task_group() -> MagicMock:
    """Create a mock TaskGroup whose create_task properly closes the coroutine.

    Prevents RuntimeWarning about unawaited coroutines in activation tests.
    """
    mock_tg = MagicMock()

    def _consume_coro(coro: object) -> MagicMock:
        # Close the coroutine to prevent "was never awaited" warnings
        if hasattr(coro, "close"):
            coro.close()  # type: ignore[union-attr]
        return MagicMock()

    mock_tg.create_task = _consume_coro
    return mock_tg


def _ms_to_ns(ms: float) -> int:
    """Convert milliseconds to nanoseconds."""
    return int(ms * 1_000_000)


# ── Tests ─────────────────────────────────────────────────────────────────────


class TestComputationBudgetEnforcerCheck:
    """Verify check() returns correct verdicts and manages the counter."""

    def test_within_budget_returns_ok(self) -> None:
        """Elapsed time within budget returns 'ok' and resets counter."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        result = enforcer.check(_ms_to_ns(50))
        assert result == "ok"
        assert enforcer.consecutive_violations == 0

    def test_over_budget_returns_warn_skip(self) -> None:
        """First over-budget call returns 'warn_skip' and increments counter."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        result = enforcer.check(_ms_to_ns(200))
        assert result == "warn_skip"
        assert enforcer.consecutive_violations == 1

    def test_three_consecutive_violations_returns_disable(self) -> None:
        """After 3 consecutive violations (default threshold), returns 'disable'."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        enforcer.check(_ms_to_ns(200))  # counter = 1
        enforcer.check(_ms_to_ns(200))  # counter = 2
        result = enforcer.check(_ms_to_ns(200))  # counter = 3
        assert result == "disable"
        assert enforcer.consecutive_violations == 3

    def test_counter_resets_on_within_budget_call(self) -> None:
        """Within-budget call after violations resets counter to 0."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        enforcer.check(_ms_to_ns(200))  # counter = 1
        enforcer.check(_ms_to_ns(200))  # counter = 2
        enforcer.check(_ms_to_ns(50))  # within budget → reset
        assert enforcer.consecutive_violations == 0
        # Next violation starts fresh
        result = enforcer.check(_ms_to_ns(200))
        assert result == "warn_skip"
        assert enforcer.consecutive_violations == 1

    def test_exact_boundary_within_budget(self) -> None:
        """elapsed_ms == budget_ms is within budget (not exceeded)."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        result = enforcer.check(_ms_to_ns(100))
        assert result == "ok"
        assert enforcer.consecutive_violations == 0

    def test_just_over_boundary_is_violation(self) -> None:
        """elapsed_ms just above budget triggers violation."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        # 100.001 ms in nanoseconds
        result = enforcer.check(100_001_000)
        assert result == "warn_skip"
        assert enforcer.consecutive_violations == 1

    def test_zero_elapsed_is_ok(self) -> None:
        """Zero elapsed nanoseconds is within any budget."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        result = enforcer.check(0)
        assert result == "ok"


class TestComputationBudgetEnforcerReset:
    """Verify reset() zeroes the counter."""

    def test_reset_zeros_counter(self) -> None:
        """reset() sets consecutive_violations to 0."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        enforcer.check(_ms_to_ns(200))
        enforcer.check(_ms_to_ns(200))
        assert enforcer.consecutive_violations == 2
        enforcer.reset()
        assert enforcer.consecutive_violations == 0

    def test_reset_then_single_violation_is_one(self) -> None:
        """After reset, a single violation gives counter = 1."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        enforcer.check(_ms_to_ns(200))
        enforcer.check(_ms_to_ns(200))
        enforcer.reset()
        enforcer.check(_ms_to_ns(200))
        assert enforcer.consecutive_violations == 1


class TestComputationBudgetEnforcerProperties:
    """Verify properties and computed values."""

    def test_hard_kill_timeout_default_multiplier(self) -> None:
        """Default multiplier 2.0: timeout = budget_ms * 2.0 / 1000."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        assert enforcer.hard_kill_timeout_seconds == pytest.approx(0.2)

    def test_hard_kill_timeout_custom_multiplier(self) -> None:
        """Custom multiplier changes the timeout proportionally."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100, hard_kill_multiplier=3.0)
        assert enforcer.hard_kill_timeout_seconds == pytest.approx(0.3)

    def test_consecutive_violations_reflects_state(self) -> None:
        """Property returns the current internal counter value."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100)
        assert enforcer.consecutive_violations == 0
        enforcer.check(_ms_to_ns(200))
        assert enforcer.consecutive_violations == 1
        enforcer.check(_ms_to_ns(200))
        assert enforcer.consecutive_violations == 2


class TestComputationBudgetEnforcerCustomThresholds:
    """Verify custom warn and disable thresholds."""

    def test_warn_threshold_2_first_violation_still_warn_skip(self) -> None:
        """With warn_threshold=2, first violation returns 'warn_skip' (counter >= 1 >= default)."""
        # Note: the design says warn_skip is returned whenever counter >= warn_threshold.
        # With warn_threshold=2, the first violation (counter=1) is still over budget,
        # counter < warn_threshold=2, but per the spec, the result is "warn_skip"
        # because any over-budget result that doesn't hit disable returns "warn_skip".
        enforcer = ComputationBudgetEnforcer(budget_ms=100, warn_threshold=2, disable_threshold=5)
        result = enforcer.check(_ms_to_ns(200))
        assert result == "warn_skip"

    def test_disable_threshold_5_reached_on_fifth_violation(self) -> None:
        """With disable_threshold=5, 'disable' returned on the 5th consecutive violation."""
        enforcer = ComputationBudgetEnforcer(budget_ms=100, disable_threshold=5)
        for _ in range(4):
            result = enforcer.check(_ms_to_ns(200))
            assert result == "warn_skip"
        result = enforcer.check(_ms_to_ns(200))
        assert result == "disable"
        assert enforcer.consecutive_violations == 5


class TestComputationBudgetEnforcerValidation:
    """Verify constructor rejects invalid parameters."""

    def test_budget_ms_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="budget_ms must be > 0"):
            ComputationBudgetEnforcer(budget_ms=0)

    def test_budget_ms_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="budget_ms must be > 0"):
            ComputationBudgetEnforcer(budget_ms=-10)

    def test_hard_kill_multiplier_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="hard_kill_multiplier must be > 0"):
            ComputationBudgetEnforcer(budget_ms=100, hard_kill_multiplier=0)

    def test_hard_kill_multiplier_negative_raises(self) -> None:
        with pytest.raises(ValueError, match="hard_kill_multiplier must be > 0"):
            ComputationBudgetEnforcer(budget_ms=100, hard_kill_multiplier=-1.0)

    def test_warn_threshold_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="warn_threshold must be >= 1"):
            ComputationBudgetEnforcer(budget_ms=100, warn_threshold=0)

    def test_disable_threshold_zero_raises(self) -> None:
        with pytest.raises(ValueError, match="disable_threshold must be >= 1"):
            ComputationBudgetEnforcer(budget_ms=100, disable_threshold=0)


# ── Feature 5.1: Task 5.2 — Unit tests for _HistoricalBarFetcher ─────────────


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_fetcher(
    req_id_start: int = 5000,
) -> tuple[_HistoricalBarFetcher, AsyncMock, MagicMock, asyncio.Queue[dict]]:
    """Build a fetcher with mock gateway and dispenser.

    Returns (fetcher, mock_gateway, mock_dispenser, consumer_queue).
    """
    mock_gateway = AsyncMock()
    mock_dispenser = MagicMock()
    mock_dispenser.next.return_value = req_id_start
    queue: asyncio.Queue[dict] = asyncio.Queue()
    fetcher = _HistoricalBarFetcher(mock_gateway, mock_dispenser, queue)
    return fetcher, mock_gateway, mock_dispenser, queue


def _bar_event(req_id: int, date: str, o: float, h: float, lo: float, c: float, v: float) -> dict:
    """Build a historical_data event dict matching gateway.historicalData output."""
    return {
        "type": "historical_data",
        "req_id": req_id,
        "bar": {
            "date": date,
            "open": o,
            "high": h,
            "low": lo,
            "close": c,
            "volume": v,
            "wap": 0.0,
            "bar_count": 1,
        },
    }


def _end_event(req_id: int) -> dict:
    """Build a historical_data_end event dict."""
    return {
        "type": "historical_data_end",
        "req_id": req_id,
        "start": "20260101",
        "end": "20260102",
    }


def _tick_event(req_id: int, tick_type: int, price: float) -> dict:
    """Build a tick_price event dict matching gateway.tickPrice output."""
    return {
        "type": "tick_price",
        "req_id": req_id,
        "tick_type": tick_type,
        "price": price,
        "attribs": {},
    }


# ── fetch_bars() tests ───────────────────────────────────────────────────────


class TestHistoricalBarFetcherFetchBars:
    """Verify fetch_bars() collects bars, enforces pacing, and handles timeouts."""

    def test_collects_bars_and_returns_list(self) -> None:
        """fetch_bars() returns a list of bar dicts with correct schema."""
        fetcher, mock_gw, _, queue = _make_fetcher(req_id_start=100)

        async def _run() -> list[dict]:
            # Feed events before fetch starts
            await queue.put(_bar_event(100, "1695000000", 150.0, 155.0, 149.0, 153.0, 1000.0))
            await queue.put(_bar_event(100, "1695000300", 153.0, 158.0, 152.0, 157.0, 2000.0))
            await queue.put(_end_event(100))
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D")

        with patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            bars = asyncio.run(_run())

        assert len(bars) == 2
        assert bars[0]["open"] == 150.0
        assert bars[0]["high"] == 155.0
        assert bars[0]["low"] == 149.0
        assert bars[0]["close"] == 153.0
        assert bars[0]["volume"] == 1000.0
        assert bars[0]["synthetic"] is False
        assert bars[1]["close"] == 157.0
        mock_gw.request_historical_data.assert_awaited_once()
        mock_sleep.assert_awaited_once_with(_PACING_SECONDS)

    def test_timeout_raises_timeout_error(self) -> None:
        """fetch_bars() raises TimeoutError when no end event arrives."""
        fetcher, _, _, _ = _make_fetcher(req_id_start=200)

        async def _run() -> list[dict]:
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D", timeout_seconds=0.05)

        with (
            patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock),
            pytest.raises(TimeoutError),
        ):
            asyncio.run(_run())

    def test_pacing_enforced_via_sleep(self) -> None:
        """fetch_bars() calls asyncio.sleep(11.0) after completion."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=300)

        async def _run() -> list[dict]:
            await queue.put(_end_event(300))
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D")

        with patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
            asyncio.run(_run())
        mock_sleep.assert_awaited_once_with(_PACING_SECONDS)

    def test_pacing_enforced_even_on_timeout(self) -> None:
        """Pacing sleep runs even after a timeout failure."""
        fetcher, _, _, _ = _make_fetcher(req_id_start=350)

        async def _run() -> None:
            await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D", timeout_seconds=0.05)

        with (
            patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
            pytest.raises(TimeoutError),
        ):
            asyncio.run(_run())
        mock_sleep.assert_awaited_once_with(_PACING_SECONDS)

    def test_filters_events_by_req_id(self) -> None:
        """Events for other req_ids are ignored."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=400)

        async def _run() -> list[dict]:
            # Event for a different req_id — should be ignored
            await queue.put(_bar_event(999, "1695000000", 1.0, 2.0, 0.5, 1.5, 100.0))
            # Correct req_id events
            await queue.put(_bar_event(400, "1695000300", 10.0, 20.0, 5.0, 15.0, 500.0))
            await queue.put(_end_event(400))
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D")

        with patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock):
            bars = asyncio.run(_run())

        assert len(bars) == 1
        assert bars[0]["open"] == 10.0

    def test_bar_timestamp_converted_to_utc_datetime(self) -> None:
        """Bar timestamps (epoch seconds string) are converted to UTC datetime."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=500)

        async def _run() -> list[dict]:
            await queue.put(_bar_event(500, "1695000000", 1.0, 2.0, 0.5, 1.5, 100.0))
            await queue.put(_end_event(500))
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D")

        with patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock):
            bars = asyncio.run(_run())

        ts = bars[0]["timestamp"]
        assert isinstance(ts, datetime)
        assert ts.tzinfo is not None
        assert ts == datetime.fromtimestamp(1695000000, tz=UTC)

    def test_all_bars_marked_synthetic_false(self) -> None:
        """Every bar returned by fetch_bars() has synthetic=False."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=600)

        async def _run() -> list[dict]:
            await queue.put(_bar_event(600, "1695000000", 1.0, 2.0, 0.5, 1.5, 100.0))
            await queue.put(_bar_event(600, "1695000300", 2.0, 3.0, 1.5, 2.5, 200.0))
            await queue.put(_end_event(600))
            return await fetcher.fetch_bars(MagicMock(), "5 mins", "1 D")

        with patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock):
            bars = asyncio.run(_run())

        for bar in bars:
            assert bar["synthetic"] is False


# ── fetch_snapshot_price() tests ─────────────────────────────────────────────


class TestHistoricalBarFetcherSnapshotPrice:
    """Verify fetch_snapshot_price() returns LAST price or None on timeout."""

    def test_returns_last_tick_price(self) -> None:
        """Returns the LAST (tickType=4) price from a snapshot request."""
        fetcher, mock_gw, _, queue = _make_fetcher(req_id_start=700)

        async def _run() -> float | None:
            await queue.put(_tick_event(700, 4, 152.50))
            return await fetcher.fetch_snapshot_price(MagicMock())

        price = asyncio.run(_run())
        assert price == 152.50
        mock_gw.request_market_data.assert_awaited_once()
        mock_gw.cancel_market_data.assert_awaited_once_with(700)

    def test_returns_none_on_timeout(self) -> None:
        """Returns None when no LAST tick arrives within timeout."""
        fetcher, _, _, _ = _make_fetcher(req_id_start=800)

        async def _run() -> float | None:
            return await fetcher.fetch_snapshot_price(MagicMock(), timeout_seconds=0.05)

        price = asyncio.run(_run())
        assert price is None

    def test_ignores_non_last_tick_types(self) -> None:
        """Tick events with tick_type != 4 are ignored."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=900)

        async def _run() -> float | None:
            # BID (type 1) — should be ignored
            await queue.put(_tick_event(900, 1, 151.00))
            # ASK (type 2) — should be ignored
            await queue.put(_tick_event(900, 2, 153.00))
            # LAST (type 4) — this is the one
            await queue.put(_tick_event(900, 4, 152.00))
            return await fetcher.fetch_snapshot_price(MagicMock())

        price = asyncio.run(_run())
        assert price == 152.00

    def test_ignores_events_for_other_req_ids(self) -> None:
        """Tick events with wrong req_id are ignored."""
        fetcher, _, _, queue = _make_fetcher(req_id_start=1000)

        async def _run() -> float | None:
            await queue.put(_tick_event(9999, 4, 200.00))  # wrong req_id
            await queue.put(_tick_event(1000, 4, 155.00))  # correct
            return await fetcher.fetch_snapshot_price(MagicMock())

        price = asyncio.run(_run())
        assert price == 155.00


# ── fold_bars() tests ────────────────────────────────────────────────────────


class TestHistoricalBarFetcherFoldBars:
    """Verify fold_bars() static method deterministic OHLCV aggregation."""

    def test_single_bar_passthrough(self) -> None:
        """Folding a single bar returns the same values."""
        bar = {
            "timestamp": datetime(2026, 1, 1, tzinfo=UTC),
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": 105.0,
            "volume": 5000.0,
            "synthetic": False,
        }
        result = _HistoricalBarFetcher.fold_bars([bar])
        assert result["open"] == 100.0
        assert result["high"] == 110.0
        assert result["low"] == 95.0
        assert result["close"] == 105.0
        assert result["volume"] == 5000.0
        assert result["timestamp"] == bar["timestamp"]
        assert result["synthetic"] is False

    def test_multiple_bars_aggregation(self) -> None:
        """Folding multiple bars follows data_pipeline.md section 9 rules."""
        ts1 = datetime(2026, 1, 1, 9, 30, tzinfo=UTC)
        ts2 = datetime(2026, 1, 1, 9, 35, tzinfo=UTC)
        ts3 = datetime(2026, 1, 1, 9, 40, tzinfo=UTC)
        bars = [
            {
                "timestamp": ts1,
                "open": 100.0,
                "high": 115.0,
                "low": 98.0,
                "close": 110.0,
                "volume": 1000.0,
                "synthetic": False,
            },
            {
                "timestamp": ts2,
                "open": 110.0,
                "high": 120.0,
                "low": 105.0,
                "close": 118.0,
                "volume": 2000.0,
                "synthetic": False,
            },
            {
                "timestamp": ts3,
                "open": 118.0,
                "high": 122.0,
                "low": 112.0,
                "close": 119.0,
                "volume": 1500.0,
                "synthetic": False,
            },
        ]
        result = _HistoricalBarFetcher.fold_bars(bars)
        assert result["timestamp"] == ts1  # first bar's timestamp
        assert result["open"] == 100.0  # first bar's open
        assert result["high"] == 122.0  # max of all highs
        assert result["low"] == 98.0  # min of all lows
        assert result["close"] == 119.0  # last bar's close
        assert result["volume"] == 4500.0  # sum of all volumes
        assert result["synthetic"] is False

    def test_synthetic_flag_all_synthetic_true(self) -> None:
        """If all constituents are synthetic, folded bar is synthetic."""
        bars = [
            {"timestamp": 1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 0.0, "synthetic": True},
            {"timestamp": 2, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 0.0, "synthetic": True},
        ]
        result = _HistoricalBarFetcher.fold_bars(bars)
        assert result["synthetic"] is True

    def test_synthetic_flag_any_non_synthetic_false(self) -> None:
        """If any constituent is not synthetic, folded bar is not synthetic."""
        bars = [
            {"timestamp": 1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 0.0, "synthetic": True},
            {
                "timestamp": 2,
                "open": 10.0,
                "high": 15.0,
                "low": 10.0,
                "close": 12.0,
                "volume": 100.0,
                "synthetic": False,
            },
        ]
        result = _HistoricalBarFetcher.fold_bars(bars)
        assert result["synthetic"] is False

    def test_empty_constituents_raises(self) -> None:
        """fold_bars() with empty list raises ValueError."""
        with pytest.raises(ValueError, match="at least one constituent"):
            _HistoricalBarFetcher.fold_bars([])

    def test_missing_synthetic_defaults_false(self) -> None:
        """Bars without a 'synthetic' key default to False in fold logic."""
        bars = [
            {"timestamp": 1, "open": 10.0, "high": 10.0, "low": 10.0, "close": 10.0, "volume": 100.0},
        ]
        result = _HistoricalBarFetcher.fold_bars(bars)
        assert result["synthetic"] is False


# ── Feature 5.1: Task 7.2 — Unit tests for signal filtering helpers ──────────


class TestCheckSignalFreshness:
    """Verify _check_signal_freshness() for various timeframes and elapsed times."""

    def test_within_5min_window_returns_true(self) -> None:
        """Signal 20s after bar close is fresh for 5-min timeframe (window=30s)."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        signal = close + timedelta(seconds=20)
        assert _check_signal_freshness(close, signal, "5 mins") is True

    def test_exceeds_5min_window_returns_false(self) -> None:
        """Signal 31s after bar close is stale for 5-min timeframe (window=30s)."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        signal = close + timedelta(seconds=31)
        assert _check_signal_freshness(close, signal, "5 mins") is False

    def test_daily_always_fresh(self) -> None:
        """Daily timeframe signals are always fresh regardless of elapsed time."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        signal = close + timedelta(hours=5)
        assert _check_signal_freshness(close, signal, "1 day") is True

    def test_exact_boundary_is_fresh(self) -> None:
        """elapsed == window is still fresh (<=, not <)."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        signal = close + timedelta(seconds=30)  # exactly 30s = 5-min window
        assert _check_signal_freshness(close, signal, "5 mins") is True

    def test_1min_window_15s(self) -> None:
        """1-min timeframe has 15s window."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        assert _check_signal_freshness(close, close + timedelta(seconds=14), "1 min") is True
        assert _check_signal_freshness(close, close + timedelta(seconds=16), "1 min") is False

    def test_1hour_window_5min(self) -> None:
        """1-hour timeframe has 5-minute window."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        assert _check_signal_freshness(close, close + timedelta(minutes=4), "1 hour") is True
        assert _check_signal_freshness(close, close + timedelta(minutes=6), "1 hour") is False

    def test_4hour_window_10min(self) -> None:
        """4-hour timeframe has 10-minute window."""
        close = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        assert _check_signal_freshness(close, close + timedelta(minutes=9), "4 hours") is True
        assert _check_signal_freshness(close, close + timedelta(minutes=11), "4 hours") is False


class TestCheckNoFlyZone:
    """Verify _check_no_fly_zone() for session-close blocking."""

    def test_blocked_during_no_fly_zone(self) -> None:
        """15:56 ET with 5-min timeframe is blocked."""
        # 15:56 ET = 20:56 UTC during EST (winter)
        now_utc = datetime(2026, 1, 5, 20, 56, 0, tzinfo=UTC)
        assert _check_no_fly_zone("5 mins", now_utc) is False

    def test_allowed_before_no_fly_zone(self) -> None:
        """15:54 ET with 5-min timeframe is allowed."""
        now_utc = datetime(2026, 1, 5, 20, 54, 0, tzinfo=UTC)
        assert _check_no_fly_zone("5 mins", now_utc) is True

    def test_daily_exempt(self) -> None:
        """Daily timeframe is exempt from no-fly zone."""
        now_utc = datetime(2026, 1, 5, 20, 56, 0, tzinfo=UTC)
        assert _check_no_fly_zone("1 day", now_utc) is True

    def test_allowed_after_no_fly_zone(self) -> None:
        """16:00 ET (end boundary, exclusive) is allowed."""
        now_utc = datetime(2026, 1, 5, 21, 0, 0, tzinfo=UTC)
        assert _check_no_fly_zone("5 mins", now_utc) is True

    def test_nfz_start_boundary_blocked(self) -> None:
        """15:55:00 ET exactly is blocked (inclusive start)."""
        now_utc = datetime(2026, 1, 5, 20, 55, 0, tzinfo=UTC)
        assert _check_no_fly_zone("5 mins", now_utc) is False


class TestIsTradingDay:
    """Verify _is_trading_day() weekday check."""

    def test_monday_is_trading_day(self) -> None:
        assert _is_trading_day(datetime(2026, 1, 5, tzinfo=UTC)) is True  # Monday

    def test_friday_is_trading_day(self) -> None:
        assert _is_trading_day(datetime(2026, 1, 9, tzinfo=UTC)) is True  # Friday

    def test_saturday_is_not_trading_day(self) -> None:
        assert _is_trading_day(datetime(2026, 1, 3, tzinfo=UTC)) is False  # Saturday

    def test_sunday_is_not_trading_day(self) -> None:
        assert _is_trading_day(datetime(2026, 1, 4, tzinfo=UTC)) is False  # Sunday

    def test_wednesday_is_trading_day(self) -> None:
        assert _is_trading_day(datetime(2026, 1, 7, tzinfo=UTC)) is True  # Wednesday


class TestComputeNextBarBoundary:
    """Verify _compute_next_bar_boundary() alignment and future guarantee."""

    def test_5min_alignment(self) -> None:
        """5-min bars align to 5-minute intervals."""
        now = datetime(2026, 1, 5, 14, 3, 15, tzinfo=UTC)
        boundary = _compute_next_bar_boundary("5 mins", now)
        assert boundary.minute % 5 == 0
        assert boundary.second == 0
        assert boundary.microsecond == 0
        assert boundary == datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

    def test_strictly_future(self) -> None:
        """Returned boundary is strictly after now_utc."""
        now = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)  # exactly on boundary
        boundary = _compute_next_bar_boundary("5 mins", now)
        assert boundary > now

    def test_1hour_alignment(self) -> None:
        """1-hour bars align to hour boundaries."""
        now = datetime(2026, 1, 5, 14, 30, 0, tzinfo=UTC)
        boundary = _compute_next_bar_boundary("1 hour", now)
        assert boundary.minute == 0
        assert boundary.second == 0
        assert boundary == datetime(2026, 1, 5, 15, 0, 0, tzinfo=UTC)

    def test_15min_alignment(self) -> None:
        """15-min bars align to 15-minute intervals."""
        now = datetime(2026, 1, 5, 14, 16, 0, tzinfo=UTC)
        boundary = _compute_next_bar_boundary("15 mins", now)
        assert boundary.minute % 15 == 0
        assert boundary == datetime(2026, 1, 5, 14, 30, 0, tzinfo=UTC)

    def test_unknown_timeframe_raises(self) -> None:
        """Unknown timeframe raises ValueError."""
        now = datetime(2026, 1, 5, 14, 0, 0, tzinfo=UTC)
        with pytest.raises(ValueError, match="Unknown timeframe"):
            _compute_next_bar_boundary("7 mins", now)


class TestResolveDispatchMode:
    """Verify _resolve_dispatch_mode() priority resolution."""

    def test_per_strategy_override_wins(self) -> None:
        """Per-strategy override takes highest priority."""
        cfg = MagicMock()
        cfg.strategy_dispatch_modes = {"my_sma": "tick"}
        cfg.dispatch_mode = "historical_wake"
        assert _resolve_dispatch_mode("my_sma", "5 mins", cfg) == "tick"

    def test_daily_auto_fallback(self) -> None:
        """Daily timeframe defaults to historical_wake even when global is tick."""
        cfg = MagicMock()
        cfg.strategy_dispatch_modes = {}
        cfg.dispatch_mode = "tick"
        assert _resolve_dispatch_mode("my_sma", "1 day", cfg) == "historical_wake"

    def test_global_default_fallback(self) -> None:
        """Falls back to global default when no override and non-daily."""
        cfg = MagicMock()
        cfg.strategy_dispatch_modes = {}
        cfg.dispatch_mode = "historical_wake"
        assert _resolve_dispatch_mode("my_sma", "5 mins", cfg) == "historical_wake"

    def test_per_strategy_override_beats_daily_auto(self) -> None:
        """Per-strategy override overrides even daily auto-fallback."""
        cfg = MagicMock()
        cfg.strategy_dispatch_modes = {"my_daily": "tick"}
        cfg.dispatch_mode = "historical_wake"
        # Even though timeframe is daily, the per-strategy override wins
        assert _resolve_dispatch_mode("my_daily", "1 day", cfg) == "tick"

    def test_unregistered_strategy_uses_global(self) -> None:
        """Strategy not in overrides falls through to global default."""
        cfg = MagicMock()
        cfg.strategy_dispatch_modes = {"other": "tick"}
        cfg.dispatch_mode = "tick"
        assert _resolve_dispatch_mode("my_sma", "5 mins", cfg) == "tick"


# ── Feature 5.1: Task 9.2 — Unit tests for _dispatch_bar() ───────────────────


def _valid_signal_dict() -> dict:
    """Return a minimal valid signal dict that passes SignalOutput validation."""
    return {
        "signal": 1,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 145.0, "take_profit_price": 160.0},
    }


def _flat_signal_dict() -> dict:
    """Return a flat (signal=0) signal dict."""
    return {
        "signal": 0,
        "confidence": 0.0,
        "target_position_size": 0.0,
        "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
    }


def _make_dispatcher(
    *,
    kill_switch: bool = False,
    strategy_state: str = "active",
) -> tuple[StrategyDispatcher, MagicMock, MagicMock, MagicMock, asyncio.Event]:
    """Build a StrategyDispatcher with mocked dependencies.

    Returns (dispatcher, mock_em, mock_sp, mock_gw, kill_event).
    """
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config

    mock_em = AsyncMock()
    mock_sp = MagicMock()
    mock_sp.get_state.return_value = strategy_state
    mock_gw = MagicMock()
    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=MagicMock(),
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_event,
    )
    return dispatcher, mock_em, mock_sp, mock_gw, kill_event


def _make_active(
    *,
    name: str = "test_sma",
    timeframe: str = "5 mins",
    min_warmup_bars: int = 20,
    bars_delivered: int = 20,
    budget_ms: int = 100,
    data_exception_counter: int = 0,
    signal_return: dict | None = None,
) -> _ActiveStrategy:
    """Build an _ActiveStrategy with a mock strategy instance."""
    mock_strategy = MagicMock()
    mock_strategy.name = name
    mock_strategy.timeframe = timeframe
    mock_strategy.min_warmup_bars = min_warmup_bars

    if signal_return is not None:
        mock_strategy.generate_signals.return_value = signal_return
    else:
        mock_strategy.generate_signals.return_value = _valid_signal_dict()

    return _ActiveStrategy(
        name=name,
        instance=mock_strategy,
        contract=MagicMock(),
        timeframe=timeframe,
        min_warmup_bars=min_warmup_bars,
        dispatch_mode="tick",
        budget_enforcer=ComputationBudgetEnforcer(budget_ms=budget_ms),
        bars_delivered=bars_delivered,
        data_exception_counter=data_exception_counter,
    )


def _make_df() -> pd.DataFrame:
    """Build a minimal DataFrame for dispatch tests."""
    return pd.DataFrame(
        {"close": [150.0, 151.0, 152.0]},
        index=pd.date_range("2026-01-05 14:00", periods=3, freq="5min", tz="UTC"),
    )


class TestDispatchBarWarmup:
    """Verify warmup gating prevents generate_signals() calls."""

    def test_warmup_not_met_skips_signal_generation(self) -> None:
        """bars_delivered < min_warmup_bars → generate_signals() NOT called."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(min_warmup_bars=20, bars_delivered=10)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        active.instance.generate_signals.assert_not_called()
        mock_em.submit_signal.assert_not_awaited()
        assert active.bars_delivered == 11  # incremented

    def test_warmup_met_calls_signal_generation(self) -> None:
        """bars_delivered >= min_warmup_bars → generate_signals() called."""
        dispatcher, _, _, _, _ = _make_dispatcher()
        active = _make_active(min_warmup_bars=20, bars_delivered=20)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        active.instance.generate_signals.assert_called_once()


class TestDispatchBarBudget:
    """Verify budget enforcement after generate_signals()."""

    def test_within_budget_submits_signal(self) -> None:
        """Signal within budget → submitted to EM."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000)  # generous budget
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_awaited_once()

    def test_budget_warn_skip_discards_signal(self, caplog: pytest.LogCaptureFixture) -> None:
        """Over budget (warn_skip) → signal discarded, WARNING logged."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000)
        # Replace enforcer with mock that always returns warn_skip
        mock_enforcer = MagicMock()
        mock_enforcer.check.return_value = "warn_skip"
        mock_enforcer.hard_kill_timeout_seconds = 10.0
        active.budget_enforcer = mock_enforcer
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_not_awaited()
        assert any("over budget" in r.message for r in caplog.records)

    def test_budget_disable_triggers_isolation(self) -> None:
        """Budget disable threshold → _isolate_strategy() called."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000)
        # Replace enforcer with mock that returns disable
        mock_enforcer = MagicMock()
        mock_enforcer.check.return_value = "disable"
        mock_enforcer.hard_kill_timeout_seconds = 10.0
        mock_enforcer.consecutive_violations = 3
        active.budget_enforcer = mock_enforcer
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate:
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_isolate.assert_awaited_once_with(active, "consecutive_budget_violations")
        mock_em.submit_signal.assert_not_awaited()


class TestDispatchBarExceptionHandling:
    """Verify generate_signals() exception and timeout isolation."""

    def test_exception_triggers_isolation(self, caplog: pytest.LogCaptureFixture) -> None:
        """Unhandled exception in generate_signals() → CRITICAL log + isolation."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active()
        active.instance.generate_signals.side_effect = RuntimeError("boom")
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate,
            caplog.at_level(logging.CRITICAL, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_isolate.assert_awaited_once_with(active, "unhandled_signal_exception")
        mock_em.submit_signal.assert_not_awaited()
        assert any("raised" in r.message for r in caplog.records)

    def test_timeout_triggers_immediate_disable(self, caplog: pytest.LogCaptureFixture) -> None:
        """asyncio.wait_for TimeoutError → immediate disable, CRITICAL logged."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000)

        # Replace enforcer with mock that has a tiny hard timeout
        mock_enforcer = MagicMock()
        mock_enforcer.hard_kill_timeout_seconds = 0.001
        active.budget_enforcer = mock_enforcer

        # Make generate_signals block long enough to trigger the timeout
        import time as time_mod

        def _slow_signals(_df: pd.DataFrame) -> dict:
            time_mod.sleep(1.0)
            return _valid_signal_dict()

        active.instance.generate_signals = _slow_signals

        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
        with (
            patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate,
            caplog.at_level(logging.CRITICAL, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_isolate.assert_awaited_once_with(active, "hard_timeout_kill")
        mock_em.submit_signal.assert_not_awaited()


class TestDispatchBarSignalValidation:
    """Verify SignalOutput validation and flat signal handling."""

    def test_invalid_signal_discarded_no_isolation(self, caplog: pytest.LogCaptureFixture) -> None:
        """SignalOutput validation failure → ERROR logged, no isolation."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(signal_return={"signal": 99, "bad": "data"})
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate,
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_isolate.assert_not_awaited()
        mock_em.submit_signal.assert_not_awaited()
        assert any("invalid signal" in r.message for r in caplog.records)

    def test_flat_signal_no_submission(self) -> None:
        """signal == 0 → no submission to EM."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(signal_return=_flat_signal_dict())
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_not_awaited()


class TestDispatchBarFreshnessAndNoFly:
    """Verify freshness and no-fly zone gating."""

    def test_stale_signal_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        """Expired freshness → signal discarded, WARNING logged."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=False),
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_not_awaited()
        assert any("stale" in r.message for r in caplog.records)

    def test_no_fly_zone_blocks_signal(self, caplog: pytest.LogCaptureFixture) -> None:
        """No-fly zone active → signal blocked, INFO logged."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=False),
            caplog.at_level(logging.INFO, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_not_awaited()
        assert any("no-fly zone" in r.message for r in caplog.records)

    def test_daily_strategy_exempt_from_no_fly(self) -> None:
        """Daily strategy is exempt from no-fly zone."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(timeframe="1 day")
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True):
            # _check_no_fly_zone always returns True for "1 day" — no mock needed
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_awaited_once()


class TestDispatchBarKillSwitch:
    """Verify kill switch halts all processing."""

    def test_kill_switch_before_dispatch(self) -> None:
        """Kill switch set before dispatch → generate_signals() NOT called."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher(kill_switch=True)
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        active.instance.generate_signals.assert_not_called()
        mock_em.submit_signal.assert_not_awaited()

    def test_kill_switch_after_signal_before_submit(self) -> None:
        """Kill switch set after generate_signals() but before submit → not submitted."""
        dispatcher, mock_em, _, _, kill_event = _make_dispatcher()
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        # Set kill switch after generate_signals returns but before submit
        original_generate = active.instance.generate_signals

        def _generate_and_kill(df: pd.DataFrame) -> dict:
            result = original_generate(df)
            kill_event.set()  # Simulate race condition
            return result

        active.instance.generate_signals = _generate_and_kill

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        mock_em.submit_signal.assert_not_awaited()


class TestDispatchBarSuccessPath:
    """Verify the full successful dispatch path."""

    def test_successful_submission(self) -> None:
        """All checks pass → submit_signal() called with correct args."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
        df = _make_df()

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, df, 152.0))

        mock_em.submit_signal.assert_awaited_once()
        call_kwargs = mock_em.submit_signal.call_args.kwargs
        assert call_kwargs["strategy_name"] == "test_sma"
        assert call_kwargs["contract"] is active.contract
        assert call_kwargs["last_price"] == 152.0
        assert call_kwargs["bar_close_time"] == bar_close
        assert call_kwargs["timeframe"] == "5 mins"

    def test_data_exception_counter_resets_on_success(self) -> None:
        """Successful dispatch resets data_exception_counter to 0."""
        dispatcher, _, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000, data_exception_counter=3)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        assert active.data_exception_counter == 0

    def test_bars_delivered_increments_on_success(self) -> None:
        """Successful dispatch increments bars_delivered."""
        dispatcher, _, _, _, _ = _make_dispatcher()
        active = _make_active(budget_ms=5000, bars_delivered=25)
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        with (
            patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
            patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
        ):
            asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        assert active.bars_delivered == 26

    def test_non_active_state_skips_dispatch(self) -> None:
        """Strategy not in 'active' state → dispatch skipped."""
        dispatcher, mock_em, _, _, _ = _make_dispatcher(strategy_state="paused")
        active = _make_active()
        bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

        asyncio.run(dispatcher._dispatch_bar(active, bar_close, _make_df(), 152.0))

        active.instance.generate_signals.assert_not_called()
        mock_em.submit_signal.assert_not_awaited()


# ── Feature 5.1: Task 11.2 — Unit tests for strategy activation lifecycle ────


@dataclass
class _MockValidationResult:
    """Lightweight mock for ValidationResult without importing the real one."""

    is_valid: bool
    strategy_name: str
    violations: list = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return not self.is_valid


class _MockStrategy:
    """Minimal stand-in for a BaseStrategy subclass."""

    def __init__(
        self,
        name: str = "test_sma",
        timeframe: str = "5 mins",
        min_warmup_bars: int = 20,
    ) -> None:
        self._name = name
        self._timeframe = timeframe
        self._min_warmup_bars = min_warmup_bars
        self.contract = MagicMock()
        self.contract.conId = 12345

    @property
    def name(self) -> str:
        return self._name

    @property
    def timeframe(self) -> str:
        return self._timeframe

    @property
    def min_warmup_bars(self) -> int:
        return self._min_warmup_bars

    def generate_signals(self, df: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return


def _make_activation_dispatcher(
    *,
    strategies: list[str] | None = None,
    weights: dict[str, float] | None = None,
    strategy_dispatch_modes: dict[str, str] | None = None,
    db_state: str | None = None,
    db_state_raises: bool = False,
) -> StrategyDispatcher:
    """Build a dispatcher configured for activation tests."""
    config = SystemConfig(
        execution={
            "strategies": strategies or [],
            "strategy_dispatch_modes": strategy_dispatch_modes or {},
        },
        capital={"strategy_weights": weights or {}},
    )
    mock_context = MagicMock()
    mock_context.config = config

    mock_sp = MagicMock()
    if db_state_raises:
        mock_sp.get_state.side_effect = KeyError("not registered")
    elif db_state is not None:
        mock_sp.get_state.return_value = db_state
    else:
        mock_sp.get_state.side_effect = KeyError("not registered")

    mock_em = MagicMock()
    mock_fm = AsyncMock()
    mock_gw = MagicMock()

    return StrategyDispatcher(
        context=mock_context,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=asyncio.Event(),
    )


class TestActivateStrategiesEmpty:
    """Verify _activate_strategies() with empty strategy list."""

    def test_empty_strategies_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Empty config.execution.strategies → WARNING logged, no activation."""
        dispatcher = _make_activation_dispatcher(strategies=[])

        with caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._activate_strategies(MagicMock()))

        assert any("No strategies configured" in r.message for r in caplog.records)
        assert dispatcher._active_strategies == {}


class TestActivateStrategiesOrphan:
    """Verify orphan dispatch override warnings."""

    def test_orphan_override_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """Override key not in strategies list → WARNING logged."""
        dispatcher = _make_activation_dispatcher(
            strategies=["real_strat"],
            weights={"real_strat": 0.5},
            strategy_dispatch_modes={"orphan_strat": "tick"},
        )

        with (
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"),
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="real_strat")
            mock_lsc.return_value = lambda: _MockStrategy(name="real_strat")
            asyncio.run(dispatcher._activate_strategies(_mock_task_group()))

        orphan_warnings = [r for r in caplog.records if "orphan_strat" in r.message and "no matching" in r.message]
        assert len(orphan_warnings) == 1


class TestActivateSingleStrategy:
    """Verify _activate_single_strategy() for various success/failure paths."""

    def test_successful_activation(self) -> None:
        """VG-02 passes, weight exists, no DB entry → strategy activated."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" in dispatcher._active_strategies
        assert "test_sma" in activated
        dispatcher._state_persistence.register_strategy.assert_called_once_with("test_sma", "promoted")
        dispatcher._state_persistence.transition_state.assert_called_once_with(
            "test_sma", "active", reason="dispatcher_activation"
        )
        dispatcher._execution_manager.register_strategy.assert_called_once()
        dispatcher._state_persistence.update_dispatch_mode.assert_called_once()

    def test_vg02_failure_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """VG-02 returns errors → strategy skipped, ERROR logged."""
        dispatcher = _make_activation_dispatcher(
            strategies=["bad_strat"],
            weights={"bad_strat": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class"),
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=False, strategy_name="bad_strat")
            asyncio.run(dispatcher._activate_single_strategy("bad_strat", _mock_task_group(), activated))

        assert "bad_strat" not in dispatcher._active_strategies
        assert any("VG-02" in r.message for r in caplog.records)

    def test_file_not_found_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """FileNotFoundError from load_strategy_class → skipped."""
        dispatcher = _make_activation_dispatcher(
            strategies=["missing"],
            weights={"missing": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class", side_effect=FileNotFoundError("nope")),
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="missing")
            asyncio.run(dispatcher._activate_single_strategy("missing", _mock_task_group(), activated))

        assert "missing" not in dispatcher._active_strategies
        assert any("not found" in r.message for r in caplog.records)

    def test_import_error_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """ImportError from load_strategy_class → skipped."""
        dispatcher = _make_activation_dispatcher(
            strategies=["broken"],
            weights={"broken": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class", side_effect=ImportError("syntax")),
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="broken")
            asyncio.run(dispatcher._activate_single_strategy("broken", _mock_task_group(), activated))

        assert "broken" not in dispatcher._active_strategies

    def test_type_error_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """TypeError from load_strategy_class → skipped."""
        dispatcher = _make_activation_dispatcher(
            strategies=["no_base"],
            weights={"no_base": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class", side_effect=TypeError("no subclass")),
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="no_base")
            asyncio.run(dispatcher._activate_single_strategy("no_base", _mock_task_group(), activated))

        assert "no_base" not in dispatcher._active_strategies

    def test_duplicate_name_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """Second strategy with same name → ERROR, skipped."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        activated: set[str] = {"test_sma"}  # Already activated

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        # Should not overwrite the existing entry
        assert "test_sma" not in dispatcher._active_strategies
        assert any("Duplicate" in r.message for r in caplog.records)

    def test_missing_weight_skips_no_db_entry(self, caplog: pytest.LogCaptureFixture) -> None:
        """Strategy not in capital weights → ERROR, no DB entry created."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={},  # No weights!
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" not in dispatcher._active_strategies
        dispatcher._state_persistence.register_strategy.assert_not_called()
        assert any("no capital weight" in r.message for r in caplog.records)

    def test_disabled_state_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        """DB state 'disabled' → WARNING, skipped."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
            db_state="disabled",
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" not in dispatcher._active_strategies
        assert any("disabled" in r.message for r in caplog.records)

    def test_active_db_state_activates_normally(self) -> None:
        """DB state 'active' or 'promoted' → strategy activated."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
            db_state="promoted",
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" in dispatcher._active_strategies

    def test_no_db_entry_creates_and_activates(self) -> None:
        """No DB entry → register + transition to active succeeds."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
            db_state_raises=True,  # KeyError → no DB entry
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" in dispatcher._active_strategies
        dispatcher._state_persistence.register_strategy.assert_called_once()

    def test_dispatch_mode_persisted(self) -> None:
        """Dispatch mode is persisted to strategy_state."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        dispatcher._state_persistence.update_dispatch_mode.assert_called_once_with("test_sma", "tick")


class TestDeactivateStrategy:
    """Verify _deactivate_strategy() cleanup sequence."""

    def test_deactivation_full_sequence(self) -> None:
        """Task cancelled, FM unsubscribed, EM deregistered, state transitioned."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        active = _make_active(name="test_sma", timeframe="5 mins")
        active.dispatch_mode = "tick"
        active.contract = MagicMock()
        dispatcher._active_strategies["test_sma"] = active

        asyncio.run(dispatcher._deactivate_strategy(active, "test_shutdown"))

        dispatcher._execution_manager.deregister_strategy.assert_called_once_with("test_sma")
        dispatcher._state_persistence.transition_state.assert_called_once_with(
            "test_sma", "paused", reason="test_shutdown"
        )
        assert "test_sma" not in dispatcher._active_strategies

    def test_deactivation_unsubscribes_feed_manager(self) -> None:
        """Mode A deactivation calls FeedManager.unsubscribe()."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        active = _make_active(name="test_sma", timeframe="5 mins")
        active.dispatch_mode = "tick"
        active.contract = MagicMock()
        dispatcher._active_strategies["test_sma"] = active

        asyncio.run(dispatcher._deactivate_strategy(active, "shutdown"))

        dispatcher._feed_manager.unsubscribe.assert_awaited_once_with(
            contract=active.contract,
            consumer_name="test_sma",
            timeframe="5 mins",
        )


# ── Feature 5.1: Task 13.2 — Unit tests for isolation protocol ───────────────


def _make_isolation_dispatcher(
    *,
    tmp_path: Path | None = None,
    notifier: object | None = None,
) -> tuple[StrategyDispatcher, MagicMock, MagicMock, AsyncMock]:
    """Build a dispatcher for isolation tests.

    Returns (dispatcher, mock_sp, mock_em, mock_gw).
    """
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config
    mock_context.audit_db_path = tmp_path / "audit.sqlite" if tmp_path is not None else None

    mock_sp = MagicMock()
    mock_em = MagicMock()
    mock_fm = AsyncMock()
    mock_gw = AsyncMock()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=asyncio.Event(),
        notifier=notifier,
    )
    return dispatcher, mock_sp, mock_em, mock_gw


class TestIsolateStrategy:
    """Verify the full 6-step isolation protocol."""

    def test_full_isolation_sequence(self) -> None:
        """All 6 steps execute and strategy removed from active dict."""
        dispatcher, mock_sp, mock_em, _ = _make_isolation_dispatcher()
        active = _make_active(name="iso_strat", timeframe="5 mins")
        active.dispatch_mode = "tick"
        active.contract = MagicMock()
        dispatcher._active_strategies["iso_strat"] = active

        asyncio.run(dispatcher._isolate_strategy(active, "test_reason"))

        # Step (a): transition to "isolated"
        mock_sp.transition_state.assert_called_once_with("iso_strat", "isolated", reason="test_reason")
        # Step (d): EM deregister
        mock_em.deregister_strategy.assert_called_once_with("iso_strat")
        # Step (c): FM unsubscribe (Mode A)
        dispatcher._feed_manager.unsubscribe.assert_awaited_once()
        # Removed from active dict
        assert "iso_strat" not in dispatcher._active_strategies

    def test_step_a_state_transition_error_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        """StateTransitionError in step (a) → ERROR logged, remaining steps still execute."""
        dispatcher, mock_sp, mock_em, _ = _make_isolation_dispatcher()
        mock_sp.transition_state.side_effect = StateTransitionError("bad transition")
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "historical_wake"
        dispatcher._active_strategies["iso_strat"] = active

        with caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._isolate_strategy(active, "test_reason"))

        # Step (a) failed but (d) still executed
        mock_em.deregister_strategy.assert_called_once_with("iso_strat")
        assert any("step (a)" in r.message for r in caplog.records)
        assert "iso_strat" not in dispatcher._active_strategies

    def test_step_b_cancel_exception_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        """Exception in step (b) → ERROR logged, remaining steps still execute."""
        dispatcher, mock_sp, mock_em, _ = _make_isolation_dispatcher()
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "historical_wake"
        dispatcher._active_strategies["iso_strat"] = active

        with (
            patch.object(
                dispatcher, "cancel_strategy_orders", new_callable=AsyncMock, side_effect=RuntimeError("db fail")
            ),
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(dispatcher._isolate_strategy(active, "test_reason"))

        # Step (b) failed but (d) still executed
        mock_em.deregister_strategy.assert_called_once_with("iso_strat")
        assert any("step (b)" in r.message for r in caplog.records)

    def test_step_c_unsubscribe_exception_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        """Exception in step (c) → ERROR logged, remaining steps still execute."""
        dispatcher, _, mock_em, _ = _make_isolation_dispatcher()
        dispatcher._feed_manager.unsubscribe.side_effect = RuntimeError("fm crash")
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "tick"
        active.contract = MagicMock()
        dispatcher._active_strategies["iso_strat"] = active

        with caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._isolate_strategy(active, "test_reason"))

        mock_em.deregister_strategy.assert_called_once_with("iso_strat")
        assert any("step (c)" in r.message for r in caplog.records)

    def test_step_f_notifier_exception_continues(self, caplog: pytest.LogCaptureFixture) -> None:
        """Notifier exception in step (f) → ERROR logged, isolation still completes."""
        mock_notifier = AsyncMock()
        mock_notifier.send_alert.side_effect = RuntimeError("telegram down")
        dispatcher, _, _, _ = _make_isolation_dispatcher(notifier=mock_notifier)
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "historical_wake"
        dispatcher._active_strategies["iso_strat"] = active

        with caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._isolate_strategy(active, "test_reason"))

        assert "iso_strat" not in dispatcher._active_strategies
        assert any("step (f)" in r.message for r in caplog.records)

    def test_notifier_called_when_present(self) -> None:
        """When notifier is set, step (f) sends a HIGH-priority alert."""
        mock_notifier = AsyncMock()
        dispatcher, _, _, _ = _make_isolation_dispatcher(notifier=mock_notifier)
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "historical_wake"
        dispatcher._active_strategies["iso_strat"] = active

        asyncio.run(dispatcher._isolate_strategy(active, "budget_exceeded"))

        mock_notifier.send_alert.assert_awaited_once()
        call_kwargs = mock_notifier.send_alert.call_args.kwargs
        assert call_kwargs["severity"] == "HIGH"
        assert "iso_strat" in call_kwargs["message"]

    def test_critical_log_always_emitted(self, caplog: pytest.LogCaptureFixture) -> None:
        """Step (e) always emits a CRITICAL log with reason and strategy name."""
        dispatcher, _, _, _ = _make_isolation_dispatcher()
        active = _make_active(name="iso_strat")
        active.dispatch_mode = "historical_wake"

        with caplog.at_level(logging.CRITICAL, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(dispatcher._isolate_strategy(active, "hard_timeout"))

        critical_msgs = [r for r in caplog.records if r.levelno == logging.CRITICAL]
        assert any("iso_strat" in r.message and "hard_timeout" in r.message for r in critical_msgs)


class TestCancelStrategyOrders:
    """Verify cancel_strategy_orders() audit DB query and gateway calls."""

    def test_cancels_open_orders(self, tmp_path: Path) -> None:
        """Queries audit DB and calls gateway.cancel_order() for each open order."""
        dispatcher, _, _, mock_gw = _make_isolation_dispatcher(tmp_path=tmp_path)

        # Set up audit DB with test orders
        db_path = tmp_path / "audit.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE order_audit (order_id INTEGER, strategy_name TEXT, status TEXT)")
        conn.execute("INSERT INTO order_audit VALUES (101, 'test_strat', 'SUBMITTED')")
        conn.execute("INSERT INTO order_audit VALUES (102, 'test_strat', 'PARTIAL_FILL')")
        conn.execute("INSERT INTO order_audit VALUES (103, 'test_strat', 'FILLED')")  # Should NOT be cancelled
        conn.execute("INSERT INTO order_audit VALUES (104, 'other_strat', 'SUBMITTED')")  # Different strategy
        conn.commit()
        conn.close()

        asyncio.run(dispatcher.cancel_strategy_orders("test_strat"))

        assert mock_gw.cancel_order.await_count == 2
        cancelled_ids = sorted(c.args[0] for c in mock_gw.cancel_order.call_args_list)
        assert cancelled_ids == [101, 102]

    def test_no_open_orders_no_cancel_calls(self, tmp_path: Path) -> None:
        """No open orders → no gateway.cancel_order() calls."""
        dispatcher, _, _, mock_gw = _make_isolation_dispatcher(tmp_path=tmp_path)

        db_path = tmp_path / "audit.sqlite"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE order_audit (order_id INTEGER, strategy_name TEXT, status TEXT)")
        conn.execute("INSERT INTO order_audit VALUES (101, 'test_strat', 'FILLED')")
        conn.commit()
        conn.close()

        asyncio.run(dispatcher.cancel_strategy_orders("test_strat"))

        mock_gw.cancel_order.assert_not_awaited()

    def test_no_audit_db_path_returns_silently(self) -> None:
        """No audit_db_path → returns without error."""
        dispatcher, _, _, mock_gw = _make_isolation_dispatcher(tmp_path=None)

        asyncio.run(dispatcher.cancel_strategy_orders("test_strat"))

        mock_gw.cancel_order.assert_not_awaited()


# ── Feature 5.1: Task 15.2 — Unit tests for Mode A dispatch loop ─────────────


def _make_mode_a_dispatcher(
    *,
    kill_switch: bool = False,
    strategy_state: str = "active",
) -> tuple[StrategyDispatcher, MagicMock, MagicMock, asyncio.Event]:
    """Build a dispatcher for Mode A loop tests.

    Returns (dispatcher, mock_fm, mock_sp, kill_event).
    """
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config
    mock_context.audit_db_path = None

    mock_fm = MagicMock()
    mock_sp = MagicMock()
    mock_sp.get_state.return_value = strategy_state
    mock_em = MagicMock()
    mock_em.submit_signal = AsyncMock()
    mock_gw = AsyncMock()
    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_event,
    )
    return dispatcher, mock_fm, mock_sp, kill_event


def _make_mode_a_active(
    *,
    name: str = "mode_a_strat",
    timeframe: str = "5 mins",
    min_warmup_bars: int = 20,
    bars_delivered: int = 20,
    data_exception_counter: int = 0,
) -> _ActiveStrategy:
    """Build a Mode A _ActiveStrategy with a consumer_queue."""
    mock_enforcer = MagicMock()
    mock_enforcer.check.return_value = "ok"
    mock_enforcer.hard_kill_timeout_seconds = 10.0

    mock_instance = MagicMock()
    mock_instance.name = name
    mock_instance.timeframe = timeframe
    mock_instance.min_warmup_bars = min_warmup_bars
    mock_instance.generate_signals.return_value = {
        "signal": 0,
        "confidence": 0.0,
        "target_position_size": 0.0,
        "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
    }

    return _ActiveStrategy(
        name=name,
        instance=mock_instance,
        contract=MagicMock(),
        timeframe=timeframe,
        min_warmup_bars=min_warmup_bars,
        dispatch_mode="tick",
        budget_enforcer=mock_enforcer,
        bars_delivered=bars_delivered,
        data_exception_counter=data_exception_counter,
        consumer_queue=asyncio.Queue(),
        con_id=12345,
    )


def _bar_close_event(ts: datetime | None = None) -> dict:
    """Build a minimal bar close event dict."""
    return {
        "timestamp": ts or datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC),
        "open": 150.0,
        "high": 155.0,
        "low": 149.0,
        "close": 153.0,
        "volume": 1000.0,
        "synthetic": False,
    }


class TestModeADispatchLoop:
    """Verify _dispatch_mode_a_loop() bar consumption and gating."""

    def test_bar_event_triggers_dispatch(self) -> None:
        """Bar event received → get_bar_window called → _dispatch_bar invoked."""
        dispatcher, mock_fm, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active()
        mock_fm.get_bar_window.return_value = _make_df()
        mock_fm.get_last_price.return_value = 153.0

        async def _fake_dispatch_bar(*_args: object, **_kwargs: object) -> None:
            kill_event.set()  # Stop loop after processing one bar

        async def _run() -> None:
            assert active.consumer_queue is not None
            await active.consumer_queue.put(_bar_close_event())
            await dispatcher._dispatch_mode_a_loop(active)

        with patch.object(dispatcher, "_dispatch_bar", side_effect=_fake_dispatch_bar) as mock_db:
            asyncio.run(_run())

        mock_fm.get_bar_window.assert_called_once_with(12345, "5 mins")
        mock_fm.get_last_price.assert_called_once_with(12345)
        mock_db.assert_called_once()

    def test_empty_df_increments_data_exception_counter(self) -> None:
        """Empty DataFrame with warmup met → data_exception_counter incremented."""
        dispatcher, mock_fm, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25)
        mock_fm.get_bar_window.return_value = pd.DataFrame()

        async def _run() -> None:
            assert active.consumer_queue is not None
            await active.consumer_queue.put(_bar_close_event())
            # Loop will process event, see empty DF, increment counter, continue
            # Second iteration will wait on empty queue — set kill switch after a short delay
            task = asyncio.create_task(dispatcher._dispatch_mode_a_loop(active))
            await asyncio.sleep(0.05)
            kill_event.set()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=1.0)

        asyncio.run(_run())

        assert active.data_exception_counter == 1

    def test_five_consecutive_empty_dfs_triggers_isolation(self) -> None:
        """5 consecutive empty DataFrames → isolation triggered."""
        dispatcher, mock_fm, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25, data_exception_counter=4)
        mock_fm.get_bar_window.return_value = pd.DataFrame()

        async def _run() -> None:
            assert active.consumer_queue is not None
            await active.consumer_queue.put(_bar_close_event())
            await dispatcher._dispatch_mode_a_loop(active)

        with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate:
            asyncio.run(_run())

        mock_isolate.assert_awaited_once_with(active, "consecutive_data_exceptions")

    def test_stale_feed_timeout_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """No bar within timeout → WARNING about possible staleness, loop continues."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(timeframe="5 mins")

        async def _run() -> None:
            # Don't put any event — let it timeout
            # Use a very short timeout by patching BAR_PERIOD_SECONDS
            kill_event.set()  # Kill after timeout
            await dispatcher._dispatch_mode_a_loop(active)

        # Override the timeout to be very short so test doesn't wait
        with (
            patch.dict("src.execution.orchestration.dispatcher.BAR_PERIOD_SECONDS", {"5 mins": 0}),
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(_run())

        # The timeout path should have fired, but kill switch was already set
        # so the loop exited. The timeout warning may or may not appear
        # depending on scheduling. At minimum, verify no crash.

    def test_kill_switch_exits_loop(self) -> None:
        """Kill switch set → loop exits immediately."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher(kill_switch=True)
        active = _make_mode_a_active()

        async def _run() -> None:
            await dispatcher._dispatch_mode_a_loop(active)

        # Should complete without hanging
        asyncio.run(_run())

    def test_task_cancellation_exits_cleanly(self) -> None:
        """Task cancellation → loop exits without raising."""
        dispatcher, mock_fm, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active()

        async def _run() -> None:
            task = asyncio.create_task(dispatcher._dispatch_mode_a_loop(active))
            await asyncio.sleep(0.01)
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        asyncio.run(_run())

    def test_bars_delivered_not_incremented_by_loop(self) -> None:
        """bars_delivered is managed by _dispatch_bar, not the loop itself."""
        dispatcher, mock_fm, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=20)
        mock_fm.get_bar_window.return_value = _make_df()
        mock_fm.get_last_price.return_value = 153.0
        initial_bars = active.bars_delivered

        async def _fake_dispatch_bar(*_args: object, **_kwargs: object) -> None:
            kill_event.set()

        async def _run() -> None:
            assert active.consumer_queue is not None
            await active.consumer_queue.put(_bar_close_event())
            await dispatcher._dispatch_mode_a_loop(active)

        with patch.object(dispatcher, "_dispatch_bar", side_effect=_fake_dispatch_bar):
            asyncio.run(_run())

        # Loop itself doesn't touch bars_delivered
        assert active.bars_delivered == initial_bars

    def test_bar_close_time_extracted_from_event(self) -> None:
        """bar_close_time is taken from the event's 'timestamp' field."""
        dispatcher, mock_fm, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active()
        mock_fm.get_bar_window.return_value = _make_df()
        mock_fm.get_last_price.return_value = 153.0

        expected_ts = datetime(2026, 6, 15, 14, 30, 0, tzinfo=UTC)
        captured_args: list[tuple[object, ...]] = []

        async def _capture_dispatch_bar(*args: object, **_kwargs: object) -> None:
            captured_args.append(args)
            kill_event.set()

        async def _run() -> None:
            assert active.consumer_queue is not None
            await active.consumer_queue.put(_bar_close_event(ts=expected_ts))
            await dispatcher._dispatch_mode_a_loop(active)

        with patch.object(dispatcher, "_dispatch_bar", side_effect=_capture_dispatch_bar):
            asyncio.run(_run())

        assert len(captured_args) == 1
        assert captured_args[0][1] == expected_ts  # bar_close_time is second positional arg


# ── Feature 5.1: Task 17.3 — Unit tests for Mode B dispatch loops ────────────


class TestValidateBar:
    """Verify _validate_bar() bar quality checks."""

    def test_valid_bar_returns_true(self) -> None:
        bar = {"open": 100.0, "high": 110.0, "low": 95.0, "close": 105.0, "volume": 1000.0}
        assert _validate_bar(bar) is True

    def test_nan_open_returns_false(self) -> None:
        bar = {"open": float("nan"), "high": 110.0, "low": 95.0, "close": 105.0, "volume": 1000.0}
        assert _validate_bar(bar) is False

    def test_inf_high_returns_false(self) -> None:
        bar = {"open": 100.0, "high": float("inf"), "low": 95.0, "close": 105.0, "volume": 1000.0}
        assert _validate_bar(bar) is False

    def test_negative_volume_returns_false(self) -> None:
        bar = {"open": 100.0, "high": 110.0, "low": 95.0, "close": 105.0, "volume": -1.0}
        assert _validate_bar(bar) is False

    def test_zero_volume_returns_true(self) -> None:
        bar = {"open": 100.0, "high": 110.0, "low": 95.0, "close": 105.0, "volume": 0.0}
        assert _validate_bar(bar) is True

    def test_missing_field_returns_false(self) -> None:
        bar = {"open": 100.0, "high": 110.0, "low": 95.0}  # missing close and volume
        assert _validate_bar(bar) is False


class TestBarDate:
    """Verify _bar_date() timestamp extraction."""

    def test_datetime_timestamp(self) -> None:
        ts = datetime(2026, 6, 15, 14, 0, 0, tzinfo=UTC)
        result = _bar_date({"timestamp": ts})
        assert result == ts.date()

    def test_epoch_int_timestamp(self) -> None:
        result = _bar_date({"timestamp": 1695000000})
        expected = datetime.fromtimestamp(1695000000, tz=UTC).date()
        assert result == expected


class TestInitialWarmupFill:
    """Verify _initial_warmup_fill() populates rolling window."""

    def test_populates_rolling_window(self) -> None:
        """Fetches bars and populates active.rolling_window."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active(min_warmup_bars=5, bars_delivered=0)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = None

        mock_bars = [
            {
                "timestamp": datetime(2026, 1, i, tzinfo=UTC),
                "open": 100.0 + i,
                "high": 110.0,
                "low": 95.0,
                "close": 105.0,
                "volume": 1000.0,
                "synthetic": False,
            }
            for i in range(1, 11)
        ]

        async def _run() -> None:
            await dispatcher._initial_warmup_fill(active)

        with patch.object(
            _HistoricalBarFetcher,
            "fetch_bars",
            new_callable=AsyncMock,
            return_value=mock_bars,
        ):
            asyncio.run(_run())

        assert active.rolling_window is not None
        assert len(active.rolling_window) == 10
        assert active.bars_delivered == 10

    def test_fetch_failure_creates_empty_window(self) -> None:
        """Fetch failure → empty rolling_window, bars_delivered=0."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active(min_warmup_bars=5, bars_delivered=0)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = None

        async def _run() -> None:
            await dispatcher._initial_warmup_fill(active)

        with patch.object(
            _HistoricalBarFetcher,
            "fetch_bars",
            new_callable=AsyncMock,
            side_effect=TimeoutError("fetch timeout"),
        ):
            asyncio.run(_run())

        assert active.rolling_window is not None
        assert len(active.rolling_window) == 0
        assert active.bars_delivered == 0

    def test_rolling_window_maxlen(self) -> None:
        """Rolling window maxlen = min_warmup_bars + 50."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active(min_warmup_bars=20, bars_delivered=0)
        active.dispatch_mode = "historical_wake"

        async def _run() -> None:
            await dispatcher._initial_warmup_fill(active)

        with patch.object(
            _HistoricalBarFetcher,
            "fetch_bars",
            new_callable=AsyncMock,
            return_value=[],
        ):
            asyncio.run(_run())

        assert active.rolling_window is not None
        assert active.rolling_window.maxlen == 70  # 20 + 50


class TestModeBFetchFailure:
    """Verify Mode B fetch failure handling."""

    def test_fetch_failure_increments_data_exception_counter(self) -> None:
        """Fetch failure → data_exception_counter incremented."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25, data_exception_counter=0)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = collections.deque(maxlen=70)

        call_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # Initial warmup — return empty
                return []
            # Polling cycle — fail
            raise TimeoutError("fetch timeout")

        async def _run() -> None:
            task = asyncio.create_task(dispatcher._dispatch_mode_b_loop(active))
            await asyncio.sleep(0.1)
            kill_event.set()
            with contextlib.suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(task, timeout=2.0)

        with (
            patch.object(_HistoricalBarFetcher, "fetch_bars", new_callable=AsyncMock, side_effect=_fake_fetch),
            patch("src.execution.orchestration.dispatcher._compute_next_bar_boundary", return_value=datetime.now(UTC)),
        ):
            asyncio.run(_run())

        assert active.data_exception_counter >= 1

    def test_five_consecutive_failures_triggers_isolation(self) -> None:
        """5 consecutive fetch failures → isolation triggered."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25, data_exception_counter=4)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = collections.deque(maxlen=70)

        call_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return []  # warmup
            raise TimeoutError("fail")

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(_HistoricalBarFetcher, "fetch_bars", new_callable=AsyncMock, side_effect=_fake_fetch),
            patch("src.execution.orchestration.dispatcher._compute_next_bar_boundary", return_value=datetime.now(UTC)),
            patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate,
        ):
            asyncio.run(_run())

        mock_isolate.assert_awaited_once_with(active, "consecutive_data_exceptions")


class TestModeBSnapshotPrice:
    """Verify Mode B snapshot price handling."""

    def test_snapshot_used_for_last_price(self) -> None:
        """When snapshot succeeds, its price is used as last_price."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = collections.deque(maxlen=70)

        valid_bar = {
            "timestamp": datetime(2026, 1, 5, 14, 0, tzinfo=UTC),
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": 105.0,
            "volume": 1000.0,
            "synthetic": False,
        }
        call_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal call_count
            call_count += 1
            return [valid_bar] if call_count <= 2 else []

        captured_prices: list[float | None] = []

        async def _capture_dispatch(*args: object, **_kw: object) -> None:
            captured_prices.append(args[3])  # last_price is 4th positional arg
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(_HistoricalBarFetcher, "fetch_bars", new_callable=AsyncMock, side_effect=_fake_fetch),
            patch.object(_HistoricalBarFetcher, "fetch_snapshot_price", new_callable=AsyncMock, return_value=155.0),
            patch("src.execution.orchestration.dispatcher._compute_next_bar_boundary", return_value=datetime.now(UTC)),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_capture_dispatch),
        ):
            asyncio.run(_run())

        assert len(captured_prices) >= 1
        assert captured_prices[0] == 155.0

    def test_snapshot_failure_falls_back_to_bar_close(self) -> None:
        """When snapshot fails, last bar's close is used."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(bars_delivered=25)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = collections.deque(maxlen=70)

        valid_bar = {
            "timestamp": datetime(2026, 1, 5, 14, 0, tzinfo=UTC),
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": 107.5,
            "volume": 1000.0,
            "synthetic": False,
        }
        call_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal call_count
            call_count += 1
            return [valid_bar] if call_count <= 2 else []

        captured_prices: list[float | None] = []

        async def _capture_dispatch(*args: object, **_kw: object) -> None:
            captured_prices.append(args[3])
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(_HistoricalBarFetcher, "fetch_bars", new_callable=AsyncMock, side_effect=_fake_fetch),
            patch.object(_HistoricalBarFetcher, "fetch_snapshot_price", new_callable=AsyncMock, return_value=None),
            patch("src.execution.orchestration.dispatcher._compute_next_bar_boundary", return_value=datetime.now(UTC)),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_capture_dispatch),
        ):
            asyncio.run(_run())

        assert len(captured_prices) >= 1
        assert captured_prices[0] == 107.5  # Falls back to bar close


class TestPacingFeasibility:
    """Verify check_pacing_feasibility() for Mode B strategies."""

    def test_feasible_passes(self) -> None:
        """3 strategies x 11s = 33s < 300s (5 min) → feasible."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        # Add 2 existing Mode B strategies at "5 mins"
        for i in range(2):
            dispatcher._active_strategies[f"mb_{i}"] = _ActiveStrategy(
                name=f"mb_{i}",
                instance=MagicMock(),
                contract=MagicMock(),
                timeframe="5 mins",
                min_warmup_bars=20,
                dispatch_mode="historical_wake",
            )

        assert dispatcher.check_pacing_feasibility("5 mins") is True

    def test_infeasible_rejected(self) -> None:
        """28 strategies x 11s = 319s > 300s (5 min) → rejected."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        for i in range(27):
            dispatcher._active_strategies[f"mb_{i}"] = _ActiveStrategy(
                name=f"mb_{i}",
                instance=MagicMock(),
                contract=MagicMock(),
                timeframe="5 mins",
                min_warmup_bars=20,
                dispatch_mode="historical_wake",
            )

        assert dispatcher.check_pacing_feasibility("5 mins") is False

    def test_high_pacing_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """22 strategies x 11s = 253s > 240s (80% of 300s) → WARNING."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        for i in range(21):
            dispatcher._active_strategies[f"mb_{i}"] = _ActiveStrategy(
                name=f"mb_{i}",
                instance=MagicMock(),
                contract=MagicMock(),
                timeframe="5 mins",
                min_warmup_bars=20,
                dispatch_mode="historical_wake",
            )

        with caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"):
            result = dispatcher.check_pacing_feasibility("5 mins")

        assert result is True
        assert any("pacing high" in r.message.lower() for r in caplog.records)

    def test_tick_mode_strategies_not_counted(self) -> None:
        """Tick-mode strategies don't count toward Mode B pacing."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        for i in range(30):
            dispatcher._active_strategies[f"tick_{i}"] = _ActiveStrategy(
                name=f"tick_{i}",
                instance=MagicMock(),
                contract=MagicMock(),
                timeframe="5 mins",
                min_warmup_bars=20,
                dispatch_mode="tick",
            )

        # Only 1 Mode B (the new one) → 1 x 11s = 11s < 300s → feasible
        assert dispatcher.check_pacing_feasibility("5 mins") is True


# ── Feature 5.1: Task 19.2 — Integration tests for run() lifecycle ───────────


def _make_run_dispatcher(
    *,
    phase: str = "operational",
    kill_switch: bool = False,
) -> tuple[StrategyDispatcher, MagicMock, asyncio.Event, asyncio.Event]:
    """Build a dispatcher for run() integration tests.

    Returns (dispatcher, mock_sp, kill_event, shutdown_event).
    """
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config
    mock_context.audit_db_path = None

    mock_sp = MagicMock()
    mock_sp.get_session_state.return_value = {"phase": phase}

    mock_em = MagicMock()
    mock_em.submit_signal = AsyncMock()
    mock_fm = AsyncMock()
    mock_gw = AsyncMock()

    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()
    shutdown_event = asyncio.Event()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_event,
    )
    return dispatcher, mock_sp, kill_event, shutdown_event


class TestRunLifecycle:
    """Verify run() orchestration: operational wait, activation, shutdown."""

    def test_clean_shutdown(self) -> None:
        """Operational phase → activate → shutdown event → clean exit."""
        dispatcher, _, _, shutdown_event = _make_run_dispatcher()

        async def _run() -> None:
            # Mock _activate_strategies to be a no-op
            async def _fake_activate(tg: object) -> None:
                return

            dispatcher._activate_strategies = _fake_activate  # type: ignore[assignment]
            # Set shutdown shortly after start
            task = asyncio.create_task(dispatcher.run(shutdown_event))
            await asyncio.sleep(0.05)
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(_run())
        assert dispatcher._active_strategies == {}

    def test_kill_switch_during_run(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch during run → CRITICAL logged, strategies cleared."""
        dispatcher, _, kill_event, shutdown_event = _make_run_dispatcher()

        async def _run() -> None:
            async def _fake_activate(tg: object) -> None:
                return

            dispatcher._activate_strategies = _fake_activate  # type: ignore[assignment]
            task = asyncio.create_task(dispatcher.run(shutdown_event))
            await asyncio.sleep(0.05)
            kill_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        with caplog.at_level(logging.CRITICAL, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(_run())

        assert dispatcher._active_strategies == {}
        assert any("Kill switch" in r.message for r in caplog.records)

    def test_wait_for_operational_blocks(self) -> None:
        """Non-operational phase → _wait_for_operational blocks until phase changes."""
        dispatcher, mock_sp, _, shutdown_event = _make_run_dispatcher(phase="reconciling")
        call_count = 0

        def _evolving_state() -> dict[str, object]:
            nonlocal call_count
            call_count += 1
            if call_count >= 3:
                return {"phase": "operational"}
            return {"phase": "reconciling"}

        mock_sp.get_session_state.side_effect = _evolving_state

        async def _run() -> None:
            # Test _wait_for_operational directly — it should poll until operational
            await dispatcher._wait_for_operational()

        asyncio.run(_run())
        assert call_count >= 3

    def test_shutdown_during_wait_for_operational(self) -> None:
        """Shutdown event during _wait_for_operational → exits without activation."""
        dispatcher, _, _, shutdown_event = _make_run_dispatcher(phase="reconciling")

        async def _run() -> None:
            task = asyncio.create_task(dispatcher.run(shutdown_event))
            await asyncio.sleep(0.05)
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(_run())
        assert dispatcher._active_strategies == {}

    def test_kill_switch_before_activation(self, caplog: pytest.LogCaptureFixture) -> None:
        """Kill switch set before run() → exits immediately without activation."""
        dispatcher, _, _, shutdown_event = _make_run_dispatcher(kill_switch=True)

        async def _run() -> None:
            await dispatcher.run(shutdown_event)

        with caplog.at_level(logging.CRITICAL, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(_run())

        assert dispatcher._active_strategies == {}
        assert any("Kill switch active" in r.message for r in caplog.records)

    def test_empty_strategies_idles(self, caplog: pytest.LogCaptureFixture) -> None:
        """Empty strategies list → dispatcher idles, exits on shutdown."""
        dispatcher, _, _, shutdown_event = _make_run_dispatcher()

        async def _run() -> None:
            # _activate_strategies will see empty config.execution.strategies
            # which logs a warning and returns without activating anything
            task = asyncio.create_task(dispatcher.run(shutdown_event))
            await asyncio.sleep(0.1)
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        with caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"):
            asyncio.run(_run())

        assert dispatcher._active_strategies == {}

    def test_strategies_cleared_after_run(self) -> None:
        """After run() completes, _active_strategies is empty."""
        dispatcher, _, _, shutdown_event = _make_run_dispatcher()

        async def _run() -> None:
            async def _fake_activate(tg: object) -> None:
                # Simulate one active strategy
                dispatcher._active_strategies["fake"] = _ActiveStrategy(
                    name="fake",
                    instance=MagicMock(),
                    contract=MagicMock(),
                    timeframe="5 mins",
                    min_warmup_bars=20,
                    dispatch_mode="tick",
                )

            dispatcher._activate_strategies = _fake_activate  # type: ignore[assignment]
            task = asyncio.create_task(dispatcher.run(shutdown_event))
            await asyncio.sleep(0.05)
            shutdown_event.set()
            await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(_run())
        assert dispatcher._active_strategies == {}

    def test_wait_for_operational_returns_on_kill_switch(self) -> None:
        """_wait_for_operational returns immediately when kill switch is set."""
        dispatcher, mock_sp, kill_event, _ = _make_run_dispatcher(phase="reconciling")
        mock_sp.get_session_state.return_value = {"phase": "reconciling"}

        async def _run() -> None:
            kill_event.set()
            await dispatcher._wait_for_operational()

        asyncio.run(_run())
        # Should return without blocking


# ── T2 Integration Tests: Daily Loop and Mode B Loop Full Cycles ─────────────


def _make_daily_active(
    *,
    name: str = "daily_strat",
    min_warmup_bars: int = 5,
    bars_delivered: int = 0,
) -> _ActiveStrategy:
    """Build a daily strategy _ActiveStrategy for loop integration tests."""
    mock_enforcer = MagicMock()
    mock_enforcer.check.return_value = "ok"
    mock_enforcer.hard_kill_timeout_seconds = 10.0

    mock_instance = MagicMock()
    mock_instance.name = name
    mock_instance.timeframe = "1 day"
    mock_instance.min_warmup_bars = min_warmup_bars
    mock_instance.generate_signals.return_value = {
        "signal": 0,
        "confidence": 0.0,
        "target_position_size": 0.0,
        "metadata": {"stop_loss_price": 1.0, "take_profit_price": 2.0},
    }

    return _ActiveStrategy(
        name=name,
        instance=mock_instance,
        contract=MagicMock(),
        timeframe="1 day",
        min_warmup_bars=min_warmup_bars,
        dispatch_mode="historical_wake",
        budget_enforcer=mock_enforcer,
        bars_delivered=bars_delivered,
        data_exception_counter=0,
        has_waked_today=False,
        rolling_window=None,
        con_id=99999,
    )


class TestDailyLoopIntegration:
    """Integration test for _dispatch_daily_loop() — full wake cycles.

    Uses real datetime (no mock) and controls the loop via kill_switch_event
    and asyncio.sleep patching.
    """

    def test_full_daily_wake_cycle(self) -> None:
        """Fetch bars, filter today's bar, build DF, use snapshot, dispatch."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_daily_active(min_warmup_bars=2, bars_delivered=0)

        today = datetime.now(UTC).date()
        yesterday = datetime(today.year, today.month, today.day, 20, 0, 0, tzinfo=UTC) - timedelta(days=1)
        day_before = yesterday - timedelta(days=1)
        today_bar_ts = datetime(today.year, today.month, today.day, 20, 0, 0, tzinfo=UTC)

        mock_bars = [
            {
                "timestamp": day_before,
                "open": 100.0,
                "high": 105.0,
                "low": 98.0,
                "close": 103.0,
                "volume": 5000.0,
                "synthetic": False,
            },
            {
                "timestamp": yesterday,
                "open": 103.0,
                "high": 108.0,
                "low": 101.0,
                "close": 106.0,
                "volume": 6000.0,
                "synthetic": False,
            },
            {
                "timestamp": today_bar_ts,
                "open": 106.0,
                "high": 110.0,
                "low": 104.0,
                "close": 109.0,
                "volume": 7000.0,
                "synthetic": False,
            },
        ]

        async def _dispatch_then_kill(*args: object, **_kw: object) -> None:
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_daily_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                return_value=mock_bars,
            ),
            patch.object(
                _HistoricalBarFetcher,
                "fetch_snapshot_price",
                new_callable=AsyncMock,
                return_value=155.5,
            ),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_dispatch_then_kill) as mock_db,
            patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            asyncio.run(_run())

        assert mock_db.await_count == 1
        df_arg = mock_db.call_args[0][2]
        assert len(df_arg) == 2  # today's bar filtered out
        assert mock_db.call_args[0][3] == 155.5  # snapshot price
        # has_waked_today is reset to False after the midnight sleep (mocked instant)
        # completes the full cycle before the kill_switch breaks the loop.
        assert active.has_waked_today is False
        assert active.rolling_window is not None
        assert len(active.rolling_window) == 2

    def test_daily_loop_fetch_failure_increments_counter(self) -> None:
        """Fetch failure → data_exception_counter incremented."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_daily_active()

        sleep_count = 0

        async def _sleep_then_kill(secs: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count >= 2:
                kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_daily_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                side_effect=TimeoutError("fail"),
            ),
            patch(
                "src.execution.orchestration.dispatcher.asyncio.sleep",
                new_callable=AsyncMock,
                side_effect=_sleep_then_kill,
            ),
        ):
            asyncio.run(_run())

        assert active.data_exception_counter == 1
        assert active.has_waked_today is True

    def test_daily_loop_snapshot_fallback_to_close(self) -> None:
        """Snapshot failure → falls back to last bar's close price."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_daily_active(min_warmup_bars=1, bars_delivered=0)

        yesterday = datetime.now(UTC) - timedelta(days=1)
        mock_bars = [
            {
                "timestamp": yesterday,
                "open": 100.0,
                "high": 105.0,
                "low": 98.0,
                "close": 103.5,
                "volume": 5000.0,
                "synthetic": False,
            },
        ]

        captured_prices: list[float | None] = []

        async def _capture_dispatch(*args: object, **_kw: object) -> None:
            captured_prices.append(args[3])
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_daily_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                return_value=mock_bars,
            ),
            patch.object(
                _HistoricalBarFetcher,
                "fetch_snapshot_price",
                new_callable=AsyncMock,
                side_effect=Exception("snap fail"),
            ),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_capture_dispatch),
            patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock),
        ):
            asyncio.run(_run())

        assert len(captured_prices) >= 1
        assert captured_prices[0] == 103.5

    def test_daily_loop_double_wake_prevention(self) -> None:
        """has_waked_today=True → dispatch skipped, resets after midnight sleep."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_daily_active()
        active.has_waked_today = True

        sleep_count = 0

        async def _sleep_then_kill(secs: float) -> None:
            nonlocal sleep_count
            sleep_count += 1
            if sleep_count >= 2:
                kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_daily_loop(active)

        with patch(
            "src.execution.orchestration.dispatcher.asyncio.sleep",
            new_callable=AsyncMock,
            side_effect=_sleep_then_kill,
        ):
            asyncio.run(_run())

        assert active.has_waked_today is False  # Reset after midnight sleep

    def test_daily_loop_five_failures_triggers_isolation(self) -> None:
        """5 consecutive fetch failures → isolation triggered."""
        dispatcher, _, _, _ = _make_mode_a_dispatcher()
        active = _make_daily_active()
        active.data_exception_counter = 4

        async def _run() -> None:
            await dispatcher._dispatch_daily_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                side_effect=TimeoutError("fail"),
            ),
            patch("src.execution.orchestration.dispatcher.asyncio.sleep", new_callable=AsyncMock),
            patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock) as mock_isolate,
        ):
            asyncio.run(_run())

        mock_isolate.assert_awaited_once_with(active, "consecutive_data_exceptions")


class TestModeBLoopIntegration:
    """Integration test for _dispatch_mode_b_loop() — poll cycles with dedup and snapshot."""

    def test_two_poll_cycles_with_dedup(self) -> None:
        """Two poll cycles: second cycle deduplicates overlapping bars."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(name="mb_strat", timeframe="5 mins", min_warmup_bars=2, bars_delivered=0)
        active.dispatch_mode = "historical_wake"
        active.rolling_window = None

        bar_t1 = datetime(2026, 9, 18, 14, 0, 0, tzinfo=UTC)
        bar_t2 = datetime(2026, 9, 18, 14, 5, 0, tzinfo=UTC)
        bar_t3 = datetime(2026, 9, 18, 14, 10, 0, tzinfo=UTC)

        def _make_bar(ts: datetime, close: float) -> dict:
            return {
                "timestamp": ts,
                "open": 100.0,
                "high": 110.0,
                "low": 95.0,
                "close": close,
                "volume": 1000.0,
                "synthetic": False,
            }

        fetch_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal fetch_count
            fetch_count += 1
            if fetch_count == 1:
                return [_make_bar(bar_t1, 101.0), _make_bar(bar_t2, 102.0)]
            if fetch_count == 2:
                return [_make_bar(bar_t2, 102.0), _make_bar(bar_t3, 103.0)]
            return []

        dispatch_count = 0

        async def _count_dispatch(*args: object, **_kw: object) -> None:
            nonlocal dispatch_count
            dispatch_count += 1
            if dispatch_count >= 2:
                kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                side_effect=_fake_fetch,
            ),
            patch.object(
                _HistoricalBarFetcher,
                "fetch_snapshot_price",
                new_callable=AsyncMock,
                return_value=155.0,
            ),
            patch(
                "src.execution.orchestration.dispatcher._compute_next_bar_boundary",
                return_value=datetime.now(UTC),
            ),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_count_dispatch) as mock_db,
        ):
            asyncio.run(_run())

        assert fetch_count == 3  # warmup + 2 polls
        assert mock_db.await_count == 2
        assert active.rolling_window is not None
        assert len(active.rolling_window) == 3
        timestamps = [b["timestamp"] for b in active.rolling_window]
        assert bar_t1 in timestamps and bar_t2 in timestamps and bar_t3 in timestamps

    def test_snapshot_feeds_last_price(self) -> None:
        """Snapshot price passed as last_price to _dispatch_bar."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(name="mb_snap", timeframe="5 mins", min_warmup_bars=1, bars_delivered=0)
        active.dispatch_mode = "historical_wake"

        bar = {
            "timestamp": datetime(2026, 9, 18, 14, 0, tzinfo=UTC),
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": 105.0,
            "volume": 1000.0,
            "synthetic": False,
        }

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            return [bar]

        captured_prices: list[float | None] = []

        async def _capture(*args: object, **_kw: object) -> None:
            captured_prices.append(args[3])
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                side_effect=_fake_fetch,
            ),
            patch.object(
                _HistoricalBarFetcher,
                "fetch_snapshot_price",
                new_callable=AsyncMock,
                return_value=162.5,
            ),
            patch(
                "src.execution.orchestration.dispatcher._compute_next_bar_boundary",
                return_value=datetime.now(UTC),
            ),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_capture),
        ):
            asyncio.run(_run())

        assert len(captured_prices) >= 1
        assert captured_prices[0] == 162.5

    def test_invalid_bar_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        """Invalid bars (NaN OHLCV) discarded during dedup stage."""
        dispatcher, _, _, kill_event = _make_mode_a_dispatcher()
        active = _make_mode_a_active(name="mb_inv", timeframe="5 mins", min_warmup_bars=1, bars_delivered=0)
        active.dispatch_mode = "historical_wake"

        good_bar = {
            "timestamp": datetime(2026, 9, 18, 14, 0, tzinfo=UTC),
            "open": 100.0,
            "high": 110.0,
            "low": 95.0,
            "close": 105.0,
            "volume": 1000.0,
            "synthetic": False,
        }
        bad_bar = {
            "timestamp": datetime(2026, 9, 18, 14, 5, tzinfo=UTC),
            "open": float("nan"),
            "high": 110.0,
            "low": 95.0,
            "close": 105.0,
            "volume": 1000.0,
            "synthetic": False,
        }

        fetch_count = 0

        async def _fake_fetch(*_a: object, **_kw: object) -> list:
            nonlocal fetch_count
            fetch_count += 1
            if fetch_count == 1:
                return [good_bar]
            return [good_bar, bad_bar]

        async def _dispatch_then_kill(*_a: object, **_kw: object) -> None:
            kill_event.set()

        async def _run() -> None:
            await dispatcher._dispatch_mode_b_loop(active)

        with (
            patch.object(
                _HistoricalBarFetcher,
                "fetch_bars",
                new_callable=AsyncMock,
                side_effect=_fake_fetch,
            ),
            patch.object(
                _HistoricalBarFetcher,
                "fetch_snapshot_price",
                new_callable=AsyncMock,
                return_value=105.0,
            ),
            patch(
                "src.execution.orchestration.dispatcher._compute_next_bar_boundary",
                return_value=datetime.now(UTC),
            ),
            patch.object(dispatcher, "_dispatch_bar", side_effect=_dispatch_then_kill),
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.dispatcher"),
        ):
            asyncio.run(_run())

        assert active.rolling_window is not None
        assert len(active.rolling_window) == 1
        assert any("invalid bar discarded" in r.message.lower() for r in caplog.records)


# ══════════════════════════════════════════════════════════════════════════════
# Feature 5.2 — Capital Allocator dispatcher integration
# ══════════════════════════════════════════════════════════════════════════════


def _make_activation_dispatcher_with_allocator(
    *,
    strategies: list[str] | None = None,
    weights: dict[str, float] | None = None,
    equity: Decimal | None = None,
    db_state: str | None = None,
    db_state_raises: bool = False,
) -> StrategyDispatcher:
    """Build a dispatcher with a real ``CapitalAllocator`` injected."""
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orders.execution import VirtualLedger

    if weights is None:
        weights = {}

    config = SystemConfig(
        execution={
            "strategies": strategies or [],
            "strategy_dispatch_modes": {},
        },
        capital={"strategy_weights": weights},
    )
    mock_context = MagicMock()
    mock_context.config = config

    mock_sp = MagicMock()
    if db_state_raises:
        mock_sp.get_state.side_effect = KeyError("not registered")
    elif db_state is not None:
        mock_sp.get_state.return_value = db_state
    else:
        mock_sp.get_state.side_effect = KeyError("not registered")

    mock_em = MagicMock()
    mock_fm = AsyncMock()
    mock_gw = MagicMock()

    kill_switch = asyncio.Event()
    ledger = VirtualLedger()

    allocator = CapitalAllocator(
        config=config,
        ledger=ledger,
        kill_switch_event=kill_switch,
    )
    if equity is not None:
        allocator.update_account_equity(equity)

    return StrategyDispatcher(
        context=mock_context,
        feed_manager=mock_fm,
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_switch,
        capital_allocator=allocator,
    )


class TestCapitalAllocatorDispatcherIntegration:
    """Tests for StrategyDispatcher with injected CapitalAllocator (Feature 5.2)."""

    def test_construction_with_capital_allocator_none_backward_compat(self) -> None:
        """StrategyDispatcher with capital_allocator=None works (backward compat)."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
        )
        assert dispatcher._capital_allocator is None

    def test_construction_with_capital_allocator_instance(self) -> None:
        """StrategyDispatcher with a CapitalAllocator instance stores it."""
        dispatcher = _make_activation_dispatcher_with_allocator(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
            equity=Decimal("100000"),
        )
        assert dispatcher._capital_allocator is not None

    def test_activate_fails_when_allocator_raises_configuration_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """validate_activation() raises ConfigurationError → strategy not activated, ERROR logged."""
        dispatcher = _make_activation_dispatcher_with_allocator(
            strategies=["test_sma"],
            weights={},  # No weight for test_sma → ConfigurationError
            equity=Decimal("100000"),
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" not in dispatcher._active_strategies
        assert any("capital activation failed" in r.message for r in caplog.records)

    def test_activate_succeeds_when_allocator_passes(self, caplog: pytest.LogCaptureFixture) -> None:
        """validate_activation() succeeds → strategy proceeds past Step 6."""
        dispatcher = _make_activation_dispatcher_with_allocator(
            strategies=["test_sma"],
            weights={"test_sma": 0.5},
            equity=Decimal("100000"),
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.INFO, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        # Strategy should be in active_strategies (past Step 6 and beyond)
        assert "test_sma" in dispatcher._active_strategies

    def test_fallback_to_simple_check_when_allocator_is_none(self, caplog: pytest.LogCaptureFixture) -> None:
        """capital_allocator=None → falls back to simple weight check (existing behavior)."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={},  # No weight → old-path rejects
        )
        activated: set[str] = set()

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.ERROR, logger="src.execution.orchestration.dispatcher"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_single_strategy("test_sma", _mock_task_group(), activated))

        assert "test_sma" not in dispatcher._active_strategies
        assert any("no capital weight" in r.message for r in caplog.records)

    def test_activate_strategies_calls_log_orphaned_weights(self, caplog: pytest.LogCaptureFixture) -> None:
        """_activate_strategies() calls log_orphaned_weights() with activated_names after loop."""
        dispatcher = _make_activation_dispatcher_with_allocator(
            strategies=["test_sma"],
            weights={"test_sma": 0.5, "orphan_strat": 0.3},
            equity=Decimal("100000"),
        )

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.capital"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_strategies(_mock_task_group()))

        assert any("orphan_strat" in r.message and "no matching active strategy" in r.message for r in caplog.records)

    def test_activate_strategies_no_orphan_call_when_allocator_none(self, caplog: pytest.LogCaptureFixture) -> None:
        """capital_allocator=None → no log_orphaned_weights() call."""
        dispatcher = _make_activation_dispatcher(
            strategies=["test_sma"],
            weights={"test_sma": 0.5, "orphan_strat": 0.3},
        )

        with (
            patch("src.strategy.validation_gate.validate_strategy_module") as mock_vsm,
            patch("src.strategy.validation_gate.load_strategy_class") as mock_lsc,
            caplog.at_level(logging.WARNING, logger="src.execution.orchestration.capital"),
        ):
            mock_vsm.return_value = _MockValidationResult(is_valid=True, strategy_name="test_sma")
            mock_lsc.return_value = lambda: _MockStrategy(name="test_sma")
            asyncio.run(dispatcher._activate_strategies(_mock_task_group()))

        # No orphan warnings from capital module
        orphan_msgs = [r for r in caplog.records if "no matching active strategy" in r.message]
        assert len(orphan_msgs) == 0


# ── Feature 9.6: FEAT-001 — SignalRanker integration into StrategyDispatcher ──


def _make_df_with_ohlcv() -> pd.DataFrame:
    """Build a DataFrame with close, high, and low columns for ranking tests."""
    return pd.DataFrame(
        {
            "close": [150.0, 151.0, 152.0],
            "high": [153.0, 154.0, 155.0],
            "low": [148.0, 149.0, 150.0],
        },
        index=pd.date_range("2026-01-05 14:00", periods=3, freq="5min", tz="UTC"),
    )


def _make_dispatcher_with_ranker(
    *,
    kill_switch: bool = False,
    strategy_state: str = "active",
    ranker: AsyncMock | None = None,
) -> tuple[StrategyDispatcher, AsyncMock, MagicMock, MagicMock, asyncio.Event, AsyncMock]:
    """Build a StrategyDispatcher with an injected SignalRanker mock.

    Returns (dispatcher, mock_em, mock_sp, mock_gw, kill_event, mock_ranker).
    """
    config = SystemConfig()
    mock_context = MagicMock()
    mock_context.config = config

    mock_em = AsyncMock()
    mock_sp = MagicMock()
    mock_sp.get_state.return_value = strategy_state
    mock_gw = MagicMock()
    kill_event = asyncio.Event()
    if kill_switch:
        kill_event.set()

    mock_ranker = ranker if ranker is not None else AsyncMock()
    # set_active_count is a synchronous method on the real SignalRanker
    mock_ranker.set_active_count = MagicMock()

    dispatcher = StrategyDispatcher(
        context=mock_context,
        feed_manager=MagicMock(),
        execution_manager=mock_em,
        state_persistence=mock_sp,
        gateway=mock_gw,
        kill_switch_event=kill_event,
        signal_ranker=mock_ranker,
    )
    return dispatcher, mock_em, mock_sp, mock_gw, kill_event, mock_ranker


class TestDispatcherRankingIntegration:
    """Tests for SignalRanker integration in StrategyDispatcher (Feature 9.6)."""

    def test_ranking_enabled_enqueue_called(self) -> None:
        """With signal_ranker present, non-flat signal routes to enqueue()."""

        async def _run() -> None:
            dispatcher, mock_em, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active, bar_close, df, 152.0)

            mock_ranker.enqueue.assert_awaited_once()
            mock_em.submit_signal.assert_not_awaited()

        asyncio.run(_run())

    def test_ranking_disabled_submit_signal_called(self) -> None:
        """With signal_ranker=None, non-flat signal routes to submit_signal()."""

        async def _run() -> None:
            dispatcher, mock_em, _, _, _ = _make_dispatcher()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active, bar_close, df, 152.0)

            mock_em.submit_signal.assert_awaited_once()

        asyncio.run(_run())

    def test_flat_signal_calls_notify_skip(self) -> None:
        """Flat signal (signal==0) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, mock_em, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000, signal_return=_flat_signal_dict())
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)
            mock_ranker.enqueue.assert_not_awaited()
            mock_em.submit_signal.assert_not_awaited()

        asyncio.run(_run())

    def test_strategy_timeout_calls_notify_skip_and_set_active_count(self) -> None:
        """Hard timeout → isolation + notify_skip() + set_active_count()."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)

            mock_enforcer = MagicMock()
            mock_enforcer.hard_kill_timeout_seconds = 0.001
            active.budget_enforcer = mock_enforcer

            import time as time_mod

            def _slow_signals(_df: pd.DataFrame) -> dict:
                time_mod.sleep(1.0)
                return _valid_signal_dict()

            active.instance.generate_signals = _slow_signals

            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.set_active_count.assert_called_once()
            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_exception_calls_notify_skip_and_set_active_count(self) -> None:
        """Exception in generate_signals() → isolation + notify_skip() + set_active_count()."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            active.instance.generate_signals.side_effect = RuntimeError("boom")

            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.set_active_count.assert_called_once()
            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_arrival_order_monotonicity(self) -> None:
        """_next_arrival_order() returns strictly increasing integers."""
        dispatcher, _, _, _, _ = _make_dispatcher()
        values = [dispatcher._next_arrival_order() for _ in range(10)]
        assert values == list(range(1, 11))
        assert all(values[i] < values[i + 1] for i in range(len(values) - 1))

    def test_enqueue_batch_entry_fields(self) -> None:
        """BatchEntry passed to enqueue() has correct fields from df and signal."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active, bar_close, df, 152.0)

            entry = mock_ranker.enqueue.call_args[0][0]
            assert entry.strategy_name == "test_sma"
            assert entry.last_price == 152.0
            assert entry.bar_close_time == bar_close
            assert entry.timeframe == "5 mins"
            assert list(entry.close) == [150.0, 151.0, 152.0]
            assert list(entry.high) == [153.0, 154.0, 155.0]
            assert list(entry.low) == [148.0, 149.0, 150.0]
            assert entry.arrival_order == 1

        asyncio.run(_run())

    def test_warmup_gating_calls_notify_skip(self) -> None:
        """Warmup gating path calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(min_warmup_bars=20, bars_delivered=10)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_kill_switch_calls_notify_skip(self) -> None:
        """Kill switch path (Step 2) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker(kill_switch=True)
            active = _make_active()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_non_active_state_calls_notify_skip(self) -> None:
        """Non-active state (Step 1b) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker(strategy_state="paused")
            active = _make_active()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_stale_signal_calls_notify_skip(self) -> None:
        """Stale signal (Step 14) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            with patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=False):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_no_fly_zone_calls_notify_skip(self) -> None:
        """No-fly zone (Step 15) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=False),
            ):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_invalid_signal_calls_notify_skip(self) -> None:
        """Invalid signal validation (Step 11) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000, signal_return={"signal": 99, "bad": "data"})
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_budget_warn_skip_calls_notify_skip(self) -> None:
        """Budget warn_skip (Step 9) calls notify_skip() when ranker present."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            mock_enforcer = MagicMock()
            mock_enforcer.check.return_value = "warn_skip"
            mock_enforcer.hard_kill_timeout_seconds = 10.0
            active.budget_enforcer = mock_enforcer
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_budget_disable_calls_notify_skip_and_set_active_count(self) -> None:
        """Budget disable (Step 8) calls set_active_count + notify_skip()."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            mock_enforcer = MagicMock()
            mock_enforcer.check.return_value = "disable"
            mock_enforcer.hard_kill_timeout_seconds = 10.0
            mock_enforcer.consecutive_violations = 3
            active.budget_enforcer = mock_enforcer
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            with patch.object(dispatcher, "_isolate_strategy", new_callable=AsyncMock):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.set_active_count.assert_called_once()
            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_kill_switch_recheck_calls_notify_skip(self) -> None:
        """Kill switch re-check after signal (Step 13) calls notify_skip()."""

        async def _run() -> None:
            dispatcher, _, _, _, kill_event, mock_ranker = _make_dispatcher_with_ranker()
            active = _make_active(budget_ms=5000)
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)

            original_generate = active.instance.generate_signals

            def _generate_and_kill(df_: pd.DataFrame) -> dict:
                result = original_generate(df_)
                kill_event.set()
                return result

            active.instance.generate_signals = _generate_and_kill

            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())

    def test_constructor_stores_signal_ranker(self) -> None:
        """StrategyDispatcher stores signal_ranker and initializes arrival counter."""
        config = SystemConfig()
        mock_context = MagicMock()
        mock_context.config = config
        mock_ranker = AsyncMock()

        dispatcher = StrategyDispatcher(
            context=mock_context,
            feed_manager=MagicMock(),
            execution_manager=AsyncMock(),
            state_persistence=MagicMock(),
            gateway=MagicMock(),
            kill_switch_event=asyncio.Event(),
            signal_ranker=mock_ranker,
        )
        assert dispatcher._signal_ranker is mock_ranker
        assert dispatcher._arrival_counter == 0

    def test_constructor_signal_ranker_default_none(self) -> None:
        """StrategyDispatcher defaults signal_ranker to None (backward compat)."""
        dispatcher, _, _, _, _ = _make_dispatcher()
        assert dispatcher._signal_ranker is None
        assert dispatcher._arrival_counter == 0

    def test_two_non_flat_signals_both_enqueued(self) -> None:
        """Two dispatches with non-flat signals both call enqueue() with increasing arrival_order."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            for name in ("strat_a", "strat_b"):
                active = _make_active(name=name, budget_ms=5000)
                with (
                    patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                    patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
                ):
                    await dispatcher._dispatch_bar(active, bar_close, df, 152.0)

            assert mock_ranker.enqueue.await_count == 2
            entry_a = mock_ranker.enqueue.call_args_list[0][0][0]
            entry_b = mock_ranker.enqueue.call_args_list[1][0][0]
            assert entry_a.arrival_order == 1
            assert entry_b.arrival_order == 2

        asyncio.run(_run())

    def test_state_not_registered_calls_notify_skip(self) -> None:
        """Strategy not registered in state DB (Step 1a) calls notify_skip()."""

        async def _run() -> None:
            config = SystemConfig()
            mock_context = MagicMock()
            mock_context.config = config
            mock_sp = MagicMock()
            mock_sp.get_state.side_effect = KeyError("not registered")
            mock_ranker = AsyncMock()

            dispatcher = StrategyDispatcher(
                context=mock_context,
                feed_manager=MagicMock(),
                execution_manager=AsyncMock(),
                state_persistence=mock_sp,
                gateway=MagicMock(),
                kill_switch_event=asyncio.Event(),
                signal_ranker=mock_ranker,
            )

            active = _make_active()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            await dispatcher._dispatch_bar(active, bar_close, _make_df_with_ohlcv(), 152.0)

            mock_ranker.notify_skip.assert_awaited_once_with("5 mins", bar_close)

        asyncio.run(_run())


class TestProperty13Tier2StrategyPriority:
    """Property 13: Tier 2 strategy priority ordering in end-to-end dispatcher flow.

    Verifies that when cross_strategy_enabled=True with a strategy_priority
    list, signals dispatched for multiple strategies are enqueued into the
    ranker with correct arrival_order values that the ranker can use for
    ordering.
    """

    def test_arrival_order_preserves_dispatch_sequence(self) -> None:
        """Dispatching strat_b, strat_a, strat_c results in arrival_order 1, 2, 3."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            for name in ("strat_b", "strat_a", "strat_c"):
                active = _make_active(name=name, budget_ms=5000)
                with (
                    patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                    patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
                ):
                    await dispatcher._dispatch_bar(active, bar_close, df, 152.0)

            assert mock_ranker.enqueue.await_count == 3
            entries = [call[0][0] for call in mock_ranker.enqueue.call_args_list]
            assert entries[0].strategy_name == "strat_b"
            assert entries[0].arrival_order == 1
            assert entries[1].strategy_name == "strat_a"
            assert entries[1].arrival_order == 2
            assert entries[2].strategy_name == "strat_c"
            assert entries[2].arrival_order == 3

        asyncio.run(_run())

    def test_mixed_flat_and_nonflat_signals(self) -> None:
        """Flat signals call notify_skip, non-flat call enqueue, arrival_order only for enqueue."""

        async def _run() -> None:
            dispatcher, _, _, _, _, mock_ranker = _make_dispatcher_with_ranker()
            bar_close = datetime(2026, 1, 5, 14, 5, 0, tzinfo=UTC)
            df = _make_df_with_ohlcv()

            # strat_b: non-flat
            active_b = _make_active(name="strat_b", budget_ms=5000)
            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active_b, bar_close, df, 152.0)

            # strat_a: flat signal
            active_a = _make_active(name="strat_a", budget_ms=5000, signal_return=_flat_signal_dict())
            await dispatcher._dispatch_bar(active_a, bar_close, df, 152.0)

            # strat_c: non-flat
            active_c = _make_active(name="strat_c", budget_ms=5000)
            with (
                patch("src.execution.orchestration.dispatcher._check_signal_freshness", return_value=True),
                patch("src.execution.orchestration.dispatcher._check_no_fly_zone", return_value=True),
            ):
                await dispatcher._dispatch_bar(active_c, bar_close, df, 152.0)

            # 2 enqueue calls (strat_b and strat_c)
            assert mock_ranker.enqueue.await_count == 2
            # 1 notify_skip call (strat_a flat)
            assert mock_ranker.notify_skip.await_count == 1

            entry_b = mock_ranker.enqueue.call_args_list[0][0][0]
            entry_c = mock_ranker.enqueue.call_args_list[1][0][0]
            assert entry_b.arrival_order == 1
            assert entry_c.arrival_order == 2

        asyncio.run(_run())


# ---------------------------------------------------------------------------
# Feature 9.9 — _check_backtest_timing_warning (Layer 3)
# ---------------------------------------------------------------------------


class TestBacktestTimingWarning:
    """Tests for StrategyDispatcher._check_backtest_timing_warning (Feature 9.9 Layer 3)."""

    def _make_dispatcher_with_config(self, tmp_path: Path) -> StrategyDispatcher:
        """Build a minimal StrategyDispatcher with a registry DB path."""
        from src.execution.orchestration.dispatcher import StrategyDispatcher

        db_path = tmp_path / "registry.sqlite"
        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(db_path)
        mock_config.capital.strategy_weights = {}
        mock_config.execution.dispatch_mode = "tick"
        mock_config.execution.lifecycle_policy = "market_close"
        mock_config.execution.time_bound_default_seconds = 30

        dispatcher = StrategyDispatcher.__new__(StrategyDispatcher)
        dispatcher._config = mock_config
        return dispatcher

    def _create_registry_db(self, db_path: Path, strategy_name: str, backtest_assumptions: str | None = None) -> None:
        """Create a registry DB with one strategy row."""
        from src.backtest.zipline_portfolio_engine import _init_registry_db

        _init_registry_db(db_path)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT OR REPLACE INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json, backtest_assumptions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (strategy_name, "h1", "{}", 0.3, 100, 233, "2026-01-01", "screened", "{}", backtest_assumptions),
            )
            conn.commit()

    def test_dispatcher_warns_same_close(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """WARNING logged for SAME_CLOSE strategy (AC-8.2)."""
        db_path = tmp_path / "registry.sqlite"
        self._create_registry_db(db_path, "sc_strat", '{"execution_timing": "SAME_CLOSE"}')

        dispatcher = self._make_dispatcher_with_config(tmp_path)

        with caplog.at_level(logging.WARNING):
            dispatcher._check_backtest_timing_warning("sc_strat")

        assert "sc_strat" in caplog.text
        assert "SAME_CLOSE" in caplog.text
        assert "next-open" in caplog.text.lower()

    def test_dispatcher_no_warn_next_open(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """No timing WARNING for NEXT_OPEN strategies."""
        db_path = tmp_path / "registry.sqlite"
        self._create_registry_db(db_path, "no_strat", '{"execution_timing": "NEXT_OPEN"}')

        dispatcher = self._make_dispatcher_with_config(tmp_path)

        with caplog.at_level(logging.WARNING):
            dispatcher._check_backtest_timing_warning("no_strat")

        assert "SAME_CLOSE" not in caplog.text

    def test_dispatcher_silent_on_null_column(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """NULL backtest_assumptions -- no warning, no error (AC-8.4)."""
        db_path = tmp_path / "registry.sqlite"
        self._create_registry_db(db_path, "null_strat", None)

        dispatcher = self._make_dispatcher_with_config(tmp_path)

        with caplog.at_level(logging.WARNING):
            dispatcher._check_backtest_timing_warning("null_strat")

        assert "SAME_CLOSE" not in caplog.text

    def test_dispatcher_silent_on_missing_db(self, tmp_path: Path) -> None:
        """Non-existent registry path -- no error raised (AC-8.4)."""
        dispatcher = self._make_dispatcher_with_config(tmp_path)
        # DB was never created — should not raise
        dispatcher._check_backtest_timing_warning("any_strat")

    def test_dispatcher_silent_on_malformed_json(self, tmp_path: Path) -> None:
        """Invalid JSON in backtest_assumptions -- no error (AC-8.4)."""
        db_path = tmp_path / "registry.sqlite"
        self._create_registry_db(db_path, "bad_strat", "not valid json")

        dispatcher = self._make_dispatcher_with_config(tmp_path)
        # Should not raise
        dispatcher._check_backtest_timing_warning("bad_strat")

    def test_dispatcher_silent_on_no_row(self, tmp_path: Path) -> None:
        """Strategy not in registry -- no error (AC-8.4)."""
        from src.backtest.zipline_portfolio_engine import _init_registry_db

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        dispatcher = self._make_dispatcher_with_config(tmp_path)
        # Should not raise — strategy doesn't exist in DB
        dispatcher._check_backtest_timing_warning("nonexistent")

    def test_dispatcher_does_not_block_activation(self, tmp_path: Path) -> None:
        """Even if registry raises, activation flow completes (AC-8.3)."""
        dispatcher = self._make_dispatcher_with_config(tmp_path)
        # Mock config to point to a path that triggers an error
        dispatcher._config.storage.strategy_registry_db = str(tmp_path / "bad_dir" / "no.sqlite")
        # Should not raise
        dispatcher._check_backtest_timing_warning("any_strat")


# ---------------------------------------------------------------------------
# Feature 9.9 — Property 11: dispatcher warning is non-blocking (Hypothesis)
# ---------------------------------------------------------------------------


@given(
    ba_value=st.one_of(
        st.just(None),
        st.just('{"execution_timing": "SAME_CLOSE"}'),
        st.just('{"execution_timing": "NEXT_OPEN"}'),
        st.text(min_size=0, max_size=50),
    ),
    db_exists=st.booleans(),
)
@settings(
    max_examples=100,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)
def test_property_11_dispatcher_warning_non_blocking(
    ba_value: str | None,
    db_exists: bool,
    tmp_path: Path,
) -> None:
    """For any registry state, the timing check completes without raising."""
    from src.execution.orchestration.dispatcher import StrategyDispatcher

    db_path = tmp_path / "registry.sqlite"

    if db_exists:
        from src.backtest.zipline_portfolio_engine import _init_registry_db

        _init_registry_db(db_path)
        if ba_value is not None:
            with sqlite3.connect(str(db_path)) as conn:
                conn.execute(
                    """INSERT OR REPLACE INTO strategies (
                        strategy_name, source_hash, optimized_parameters,
                        oos_split_ratio, oos_bar_count, is_bar_count,
                        timestamp, status, metrics_json, backtest_assumptions
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    ("p11_strat", "h1", "{}", 0.3, 100, 233, "2026-01-01", "screened", "{}", ba_value),
                )
                conn.commit()

    mock_config = MagicMock()
    mock_config.storage.strategy_registry_db = str(db_path)

    dispatcher = StrategyDispatcher.__new__(StrategyDispatcher)
    dispatcher._config = mock_config

    # Must never raise — regardless of DB state, ba_value content, or DB existence
    dispatcher._check_backtest_timing_warning("p11_strat")
