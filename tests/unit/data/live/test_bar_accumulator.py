# Feature: live-market-data-feed-bar-aggregator
# Task 3.2: Unit tests for BarAccumulator
"""Unit tests for BarAccumulator — tick-to-bar construction.

All tests mock asyncio.AbstractEventLoop with call_later capturing
the callback + delay.  No real event loop required.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.data.live.bar_accumulator import TICK_TYPE_LAST, TICK_TYPE_LAST_SIZE, BarAccumulator


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_mock_loop() -> MagicMock:
    """Create a mock event loop that captures call_later invocations."""
    loop = MagicMock()
    # call_later returns a TimerHandle-like mock
    loop.call_later.return_value = MagicMock()
    return loop


def _make_accumulator(
    *,
    con_id: int = 265598,
    symbol: str = "AAPL",
    bar_period_seconds: int = 300,
    allow_outside_rth: bool = True,
    is_within_rth: Any = None,
    loop: MagicMock | None = None,
) -> tuple[BarAccumulator, list[dict[str, Any]], MagicMock]:
    """Create a BarAccumulator with a collecting callback and mock loop."""
    collected: list[dict[str, Any]] = []

    def on_bar(cid: int, bar: dict[str, Any]) -> None:
        collected.append(bar)

    mock_loop = loop if loop is not None else _make_mock_loop()

    acc = BarAccumulator(
        con_id=con_id,
        symbol=symbol,
        bar_period_seconds=bar_period_seconds,
        on_bar_completed=on_bar,
        loop=mock_loop,
        allow_outside_rth=allow_outside_rth,
        is_within_rth=is_within_rth,
    )
    return acc, collected, mock_loop


def _set_bar_timestamp(acc: BarAccumulator, ts: datetime) -> None:
    """Manually set the current bar timestamp for deterministic testing."""
    acc._current_bar_timestamp = ts


def _utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0) -> datetime:
    """Shorthand for UTC-aware datetime construction."""
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# ══════════════════════════════════════════════════════════════════════════════
# Tick constants
# ══════════════════════════════════════════════════════════════════════════════


class TestTickTypeConstants:
    """Verify TICK_TYPE_LAST and TICK_TYPE_LAST_SIZE match IBKR spec."""

    def test_tick_type_last_is_4(self) -> None:
        assert TICK_TYPE_LAST == 4

    def test_tick_type_last_size_is_5(self) -> None:
        assert TICK_TYPE_LAST_SIZE == 5


# ══════════════════════════════════════════════════════════════════════════════
# Single tick → timer fire → completed bar
# ══════════════════════════════════════════════════════════════════════════════


class TestSingleTickBar:
    """Single tick followed by timer fire produces a correct bar."""

    def test_single_tick_produces_bar(self) -> None:
        acc, collected, mock_loop = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(150.50, _utc(2024, 6, 15, 14, 2, 30))
        acc.on_tick_size(100.0)

        acc._on_timer_fire()

        assert len(collected) == 1
        bar = collected[0]
        assert bar["open"] == 150.50
        assert bar["high"] == 150.50
        assert bar["low"] == 150.50
        assert bar["close"] == 150.50
        assert bar["volume"] == 100.0
        assert bar["synthetic"] is False
        assert bar["con_id"] == 265598
        assert bar["symbol"] == "AAPL"
        assert bar["type"] == "bar"
        assert bar["timestamp"] == ts
        assert bar["timestamp"].tzinfo is not None


# ══════════════════════════════════════════════════════════════════════════════
# Multiple ticks → correct OHLCV
# ══════════════════════════════════════════════════════════════════════════════


class TestMultipleTicksBar:
    """Multiple ticks produce correct open/high/low/close/volume."""

    def test_ohlcv_computed_correctly(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        now = _utc(2024, 6, 15, 14, 1, 0)
        acc.on_tick_price(100.0, now)  # open
        acc.on_tick_size(50.0)
        acc.on_tick_price(105.0, now)  # new high
        acc.on_tick_size(30.0)
        acc.on_tick_price(98.0, now)  # new low
        acc.on_tick_size(20.0)
        acc.on_tick_price(102.0, now)  # close
        acc.on_tick_size(40.0)

        acc._on_timer_fire()

        assert len(collected) == 1
        bar = collected[0]
        assert bar["open"] == 100.0
        assert bar["high"] == 105.0
        assert bar["low"] == 98.0
        assert bar["close"] == 102.0
        assert bar["volume"] == pytest.approx(140.0)
        assert bar["synthetic"] is False


# ══════════════════════════════════════════════════════════════════════════════
# Placeholder bars
# ══════════════════════════════════════════════════════════════════════════════


class TestPlaceholderBars:
    """Zero-tick periods generate synthetic placeholder bars."""

    def test_placeholder_when_previous_bar_exists_and_within_rth(self) -> None:
        """Zero ticks + previous bar + within RTH → placeholder."""
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts1 = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts1)
        acc._started = True

        # First bar with real ticks
        acc.on_tick_price(150.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(100.0)
        acc._on_timer_fire()

        assert len(collected) == 1
        assert collected[0]["synthetic"] is False

        # Second bar with zero ticks → placeholder
        acc._on_timer_fire()

        assert len(collected) == 2
        bar = collected[1]
        assert bar["synthetic"] is True
        assert bar["open"] == 150.0
        assert bar["high"] == 150.0
        assert bar["low"] == 150.0
        assert bar["close"] == 150.0
        assert bar["volume"] == 0.0

    def test_no_placeholder_when_no_previous_bar(self, caplog: pytest.LogCaptureFixture) -> None:
        """Zero ticks + no previous bar → skip, log WARNING."""
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc._on_timer_fire()

        assert len(collected) == 0
        assert "No previous bar" in caplog.text

    def test_no_placeholder_outside_rth_when_not_allowed(self) -> None:
        """Zero ticks + outside RTH + allow_outside_rth=False → no bar."""

        def rth_false(_con_id: int, _utc_now: datetime) -> bool:
            return False

        acc, collected, _ = _make_accumulator(allow_outside_rth=False, is_within_rth=rth_false)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        # Produce a real bar first so has_previous_bar is True
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(10.0)
        acc._on_timer_fire()
        assert len(collected) == 1

        # Now zero ticks, outside RTH
        acc._on_timer_fire()
        assert len(collected) == 1  # no new bar

    def test_placeholder_outside_rth_when_allowed(self) -> None:
        """Zero ticks + outside RTH + allow_outside_rth=True → placeholder emitted."""
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        # Real bar first
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(10.0)
        acc._on_timer_fire()

        # Zero ticks, allow_outside_rth=True
        acc._on_timer_fire()
        assert len(collected) == 2
        assert collected[1]["synthetic"] is True

    def test_only_tick_size_no_tick_price_treated_as_zero_tick(self) -> None:
        """Only tickSize events (no tickPrice) → treated as zero-tick, placeholder (EC-19)."""
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        # Real bar first
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(50.0)
        acc._on_timer_fire()
        assert len(collected) == 1

        # Only tick_size, no tick_price
        acc.on_tick_size(200.0)
        acc._on_timer_fire()

        assert len(collected) == 2
        bar = collected[1]
        # This is a placeholder because _has_ticks remains False
        # (only on_tick_price sets _has_ticks)
        assert bar["synthetic"] is True
        assert bar["volume"] == 0.0  # volume from tick_size is discarded for synthetic


# ══════════════════════════════════════════════════════════════════════════════
# Timer alignment
# ══════════════════════════════════════════════════════════════════════════════


class TestTimerAlignment:
    """start() aligns to bar boundary correctly."""

    def test_start_at_02_30_with_5min_bars_fires_at_05_00(self) -> None:
        """Start at :02:30 → first fire at :05:00 = 150s delay."""
        acc, _, mock_loop = _make_accumulator(bar_period_seconds=300)

        # _seconds_to_next_boundary for 02:30 with 300s period
        utc_now = _utc(2024, 6, 15, 14, 2, 30)
        delay = acc._seconds_to_next_boundary(utc_now)

        assert delay == pytest.approx(150.0)

    def test_bar_timestamp_is_period_open(self) -> None:
        """Bar timestamp = start of the period boundary, not close."""
        acc, _, _ = _make_accumulator(bar_period_seconds=300)

        utc_now = _utc(2024, 6, 15, 14, 2, 30)
        bar_open = acc._compute_bar_open(utc_now)

        assert bar_open == _utc(2024, 6, 15, 14, 0, 0)

    def test_60_second_bar_period_supported(self) -> None:
        """Bar period supports 60 seconds (Req 2.3)."""
        acc, _, _ = _make_accumulator(bar_period_seconds=60)

        utc_now = _utc(2024, 6, 15, 14, 0, 45)
        delay = acc._seconds_to_next_boundary(utc_now)

        assert delay == pytest.approx(15.0)

    def test_boundary_alignment_from_midnight(self) -> None:
        """300s boundaries align to :00, :05, :10, etc."""
        acc, _, _ = _make_accumulator(bar_period_seconds=300)

        for minute in [0, 5, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55]:
            utc_now = _utc(2024, 6, 15, 14, minute, 0)
            bar_open = acc._compute_bar_open(utc_now)
            assert bar_open.minute == minute
            assert bar_open.second == 0

    def test_exact_boundary_gives_full_period_delay(self) -> None:
        """Starting exactly on a boundary → delay = full bar period."""
        acc, _, _ = _make_accumulator(bar_period_seconds=300)

        utc_now = _utc(2024, 6, 15, 14, 5, 0)
        delay = acc._seconds_to_next_boundary(utc_now)

        assert delay == pytest.approx(300.0)


# ══════════════════════════════════════════════════════════════════════════════
# stop() flushes partial bar
# ══════════════════════════════════════════════════════════════════════════════


class TestStopFlush:
    """stop() flushes partial bar with ticks (Req 2.13)."""

    def test_stop_flushes_partial_bar(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(150.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(75.0)

        acc.stop()

        assert len(collected) == 1
        bar = collected[0]
        assert bar["open"] == 150.0
        assert bar["volume"] == 75.0
        assert bar["synthetic"] is False

    def test_stop_with_no_ticks_no_emission(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.stop()

        assert len(collected) == 0


# ══════════════════════════════════════════════════════════════════════════════
# pause() / resume()
# ══════════════════════════════════════════════════════════════════════════════


class TestPauseResume:
    """pause() cancels timer, resume() restarts timer chain."""

    def test_pause_cancels_timer(self) -> None:
        acc, _, mock_loop = _make_accumulator()
        handle = MagicMock()
        acc._timer_handle = handle
        acc._started = True

        acc.pause()

        assert acc._paused is True
        handle.cancel.assert_called_once()
        assert acc._timer_handle is None

    def test_resume_restarts_timer(self) -> None:
        acc, _, mock_loop = _make_accumulator()
        acc._started = True
        acc._paused = True

        acc.resume()

        assert acc._paused is False
        mock_loop.call_later.assert_called()

    def test_ticks_ignored_while_paused(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True
        acc._paused = True

        acc.on_tick_price(150.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(100.0)

        assert acc._has_ticks is False
        assert acc._volume == 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Tick boundary edge case (EC-3)
# ══════════════════════════════════════════════════════════════════════════════


class TestTickBoundaryEdge:
    """Tick at exact bar boundary belongs to new bar period (EC-3)."""

    def test_tick_at_boundary_belongs_to_new_bar(self) -> None:
        """Timer fires first (closing old bar), then tick arrives for new period."""
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        # First period ticks
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 2, 0))
        acc.on_tick_size(50.0)

        # Timer fires — closes first bar, resets state
        acc._on_timer_fire()
        assert len(collected) == 1
        assert collected[0]["close"] == 100.0

        # Tick arrives exactly at next boundary — belongs to new period
        acc.on_tick_price(101.0, _utc(2024, 6, 15, 14, 5, 0))
        acc.on_tick_size(25.0)

        # Timer fires — closes second bar
        acc._on_timer_fire()
        assert len(collected) == 2
        assert collected[1]["open"] == 101.0
        assert collected[1]["close"] == 101.0


# ══════════════════════════════════════════════════════════════════════════════
# OHLCV invariants
# ══════════════════════════════════════════════════════════════════════════════


class TestOHLCVInvariants:
    """All emitted bars satisfy high >= max(open,close), low <= min(open,close), volume >= 0."""

    def test_invariants_hold_for_real_bar(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(50.0)
        acc.on_tick_price(110.0, _utc(2024, 6, 15, 14, 2, 0))
        acc.on_tick_size(30.0)
        acc.on_tick_price(95.0, _utc(2024, 6, 15, 14, 3, 0))
        acc.on_tick_size(20.0)
        acc.on_tick_price(105.0, _utc(2024, 6, 15, 14, 4, 0))
        acc.on_tick_size(10.0)

        acc._on_timer_fire()

        bar = collected[0]
        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["volume"] >= 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Properties: last_completed_bar, has_previous_bar
# ══════════════════════════════════════════════════════════════════════════════


class TestBarProperties:
    """last_completed_bar and has_previous_bar track state correctly."""

    def test_last_completed_bar_initially_none(self) -> None:
        acc, _, _ = _make_accumulator()
        assert acc.last_completed_bar is None

    def test_has_previous_bar_initially_false(self) -> None:
        acc, _, _ = _make_accumulator()
        assert acc.has_previous_bar is False

    def test_last_completed_bar_updated_after_emission(self) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(50.0)
        acc._on_timer_fire()

        assert acc.last_completed_bar is not None
        assert acc.last_completed_bar["close"] == 100.0
        assert acc.has_previous_bar is True


# ══════════════════════════════════════════════════════════════════════════════
# Invalid tick guards
# ══════════════════════════════════════════════════════════════════════════════


class TestInvalidTickGuards:
    """NaN, Inf, negative, zero tick prices/sizes are discarded with WARNING."""

    def test_nan_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_price(float("nan"), _utc(2024, 6, 15, 14, 1, 0))

        assert acc._has_ticks is False
        assert "invalid tick price" in caplog.text.lower()

    def test_inf_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, _, _ = _make_accumulator()
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_price(float("inf"), _utc(2024, 6, 15, 14, 1, 0))

        assert acc._has_ticks is False

    def test_negative_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, _, _ = _make_accumulator()
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_price(-1.0, _utc(2024, 6, 15, 14, 1, 0))

        assert acc._has_ticks is False

    def test_zero_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, _, _ = _make_accumulator()
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_price(0.0, _utc(2024, 6, 15, 14, 1, 0))

        assert acc._has_ticks is False

    def test_nan_size_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, _, _ = _make_accumulator()
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_size(float("nan"))

        assert acc._volume == 0.0

    def test_negative_size_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, _, _ = _make_accumulator()
        acc._started = True

        with caplog.at_level(logging.WARNING):
            acc.on_tick_size(-5.0)

        assert acc._volume == 0.0

    def test_valid_ticks_after_invalid_still_work(self) -> None:
        """Valid ticks after invalid ones are processed normally."""
        acc, collected, _ = _make_accumulator()
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(float("nan"), _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 1))
        acc.on_tick_size(50.0)

        acc._on_timer_fire()

        assert len(collected) == 1
        assert collected[0]["open"] == 100.0


# ══════════════════════════════════════════════════════════════════════════════
# Callback invocation
# ══════════════════════════════════════════════════════════════════════════════


class TestCallbackInvocation:
    """on_bar_completed called exactly once per timer fire with ticks."""

    def test_callback_called_once(self) -> None:
        call_count = 0

        def counting_callback(cid: int, bar: dict[str, Any]) -> None:
            nonlocal call_count
            call_count += 1

        mock_loop = _make_mock_loop()
        acc = BarAccumulator(
            con_id=1,
            symbol="TEST",
            bar_period_seconds=300,
            on_bar_completed=counting_callback,
            loop=mock_loop,
            allow_outside_rth=True,
        )

        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc.on_tick_size(50.0)

        acc._on_timer_fire()

        assert call_count == 1

    def test_callback_receives_correct_con_id(self) -> None:
        received_ids: list[int] = []

        def id_callback(cid: int, bar: dict[str, Any]) -> None:
            received_ids.append(cid)

        mock_loop = _make_mock_loop()
        acc = BarAccumulator(
            con_id=42,
            symbol="TEST",
            bar_period_seconds=300,
            on_bar_completed=id_callback,
            loop=mock_loop,
            allow_outside_rth=True,
        )

        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc._on_timer_fire()

        assert received_ids == [42]


# ══════════════════════════════════════════════════════════════════════════════
# start() idempotency and call_later scheduling
# ══════════════════════════════════════════════════════════════════════════════


class TestStartBehavior:
    """start() schedules call_later and is idempotent."""

    def test_start_schedules_call_later(self) -> None:
        acc, _, mock_loop = _make_accumulator()
        acc.start()

        mock_loop.call_later.assert_called_once()
        args = mock_loop.call_later.call_args
        delay = args[0][0]
        callback = args[0][1]
        assert delay > 0
        assert callback == acc._on_timer_fire

    def test_start_idempotent(self) -> None:
        acc, _, mock_loop = _make_accumulator()
        acc.start()
        acc.start()  # second call should be no-op

        assert mock_loop.call_later.call_count == 1


# ══════════════════════════════════════════════════════════════════════════════
# Timer chain continuation
# ══════════════════════════════════════════════════════════════════════════════


class TestTimerChain:
    """Timer fire schedules the next timer at bar_period_seconds."""

    def test_timer_fire_schedules_next(self) -> None:
        acc, _, mock_loop = _make_accumulator(bar_period_seconds=300)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        mock_loop.call_later.reset_mock()
        acc._on_timer_fire()

        mock_loop.call_later.assert_called_once()
        delay = mock_loop.call_later.call_args[0][0]
        assert delay == pytest.approx(300.0)

    def test_bar_timestamp_advances_by_period(self) -> None:
        acc, _, _ = _make_accumulator(bar_period_seconds=300)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc._on_timer_fire()

        expected_next = _utc(2024, 6, 15, 14, 5, 0)
        assert acc._current_bar_timestamp == expected_next


# ══════════════════════════════════════════════════════════════════════════════
# Synthetic bar logging
# ══════════════════════════════════════════════════════════════════════════════


class TestSyntheticBarLogging:
    """Synthetic bars logged at DEBUG level (Req 2.14)."""

    def test_synthetic_bar_logged_at_debug(self, caplog: pytest.LogCaptureFixture) -> None:
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(2024, 6, 15, 14, 0, 0)
        _set_bar_timestamp(acc, ts)
        acc._started = True

        # Real bar first
        acc.on_tick_price(100.0, _utc(2024, 6, 15, 14, 1, 0))
        acc._on_timer_fire()

        # Synthetic bar
        with caplog.at_level(logging.DEBUG):
            acc._on_timer_fire()

        assert len(collected) == 2
        assert "Synthetic bar generated" in caplog.text
