# Feature: live-market-data-feed-bar-aggregator
# Property tests for BarAccumulator (Properties 1, 2, 3, 7, 16, 22)
"""Property-based tests for BarAccumulator correctness invariants.

Each test is tagged with its property number and title from the design
document.  Minimum 100 examples per property, deadline=None (CI profile).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.data.live.bar_accumulator import BarAccumulator


# ── Shared helpers ────────────────────────────────────────────────────────────


def _make_mock_loop() -> MagicMock:
    """Create a mock event loop that captures call_later invocations."""
    loop = MagicMock()
    loop.call_later.return_value = MagicMock()
    return loop


def _make_accumulator(
    *,
    bar_period_seconds: int = 300,
    allow_outside_rth: bool = True,
    is_within_rth: Any = None,
) -> tuple[BarAccumulator, list[dict[str, Any]], MagicMock]:
    """Create a BarAccumulator with a collecting callback and mock loop."""
    collected: list[dict[str, Any]] = []

    def on_bar(cid: int, bar: dict[str, Any]) -> None:
        collected.append(bar)

    mock_loop = _make_mock_loop()

    acc = BarAccumulator(
        con_id=1,
        symbol="TEST",
        bar_period_seconds=bar_period_seconds,
        on_bar_completed=on_bar,
        loop=mock_loop,
        allow_outside_rth=allow_outside_rth,
        is_within_rth=is_within_rth,
    )
    return acc, collected, mock_loop


def _utc(hour: int = 14, minute: int = 0, second: int = 0) -> datetime:
    """Shorthand for a UTC-aware datetime on a fixed date."""
    return datetime(2024, 6, 15, hour, minute, second, tzinfo=UTC)


# ── Hypothesis strategies ─────────────────────────────────────────────────────

# Positive finite prices: 0.01 to 10_000.0
_price_st = st.floats(min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False)

# Non-negative finite sizes: 0.0 to 1_000_000.0
_size_st = st.floats(min_value=0.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False)

# A (price, size) tick pair
_tick_pair_st = st.tuples(_price_st, _size_st)

# Non-empty sequence of tick pairs (1 to 50 ticks per bar)
_tick_sequence_st = st.lists(_tick_pair_st, min_size=1, max_size=50)

# Bar period seconds: must be >=60, use multiples of 60
_bar_period_st = st.sampled_from([60, 120, 300, 600, 900, 3600])


# ══════════════════════════════════════════════════════════════════════════════
# Property 1: Tick-to-Bar OHLCV Fold
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty1TickToBarOHLCVFold:
    """# Feature: live-market-data-feed-bar-aggregator, Property 1: Tick-to-Bar OHLCV Fold

    For any non-empty sequence of (price, size) tick pairs within a single
    bar period, the emitted bar SHALL have open equals first price, high
    equals max(prices), low equals min(prices), close equals last price,
    volume equals sum(sizes), synthetic equals False.
    """

    @given(ticks=_tick_sequence_st)
    @settings(max_examples=200)
    def test_property_1_ohlcv_fold(self, ticks: list[tuple[float, float]]) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        now = _utc(14, 1, 0)
        for price, size in ticks:
            acc.on_tick_price(price, now)
            acc.on_tick_size(size)

        acc._on_timer_fire()

        assert len(collected) == 1
        bar = collected[0]

        prices = [p for p, _ in ticks]
        sizes = [s for _, s in ticks]

        assert bar["open"] == prices[0]
        assert bar["high"] == max(prices)
        assert bar["low"] == min(prices)
        assert bar["close"] == prices[-1]
        assert bar["volume"] == pytest.approx(sum(sizes))
        assert bar["synthetic"] is False


# ══════════════════════════════════════════════════════════════════════════════
# Property 2: OHLCV Invariant — All Completed Bars
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty2OHLCVInvariant:
    """# Feature: live-market-data-feed-bar-aggregator, Property 2: OHLCV Invariant — All Completed Bars

    For any bar emitted by BarAccumulator, high >= max(open, close),
    low <= min(open, close), and volume >= 0.0.
    """

    @given(ticks=_tick_sequence_st)
    @settings(max_examples=200)
    def test_property_2_invariant_real_bars(self, ticks: list[tuple[float, float]]) -> None:
        acc, collected, _ = _make_accumulator()
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        now = _utc(14, 1, 0)
        for price, size in ticks:
            acc.on_tick_price(price, now)
            acc.on_tick_size(size)

        acc._on_timer_fire()

        assert len(collected) == 1
        bar = collected[0]

        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["volume"] >= 0.0

    @given(ticks=_tick_sequence_st)
    @settings(max_examples=100)
    def test_property_2_invariant_synthetic_bars(self, ticks: list[tuple[float, float]]) -> None:
        """Synthetic bars also satisfy invariants (OHLC all equal prev close)."""
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        # Emit a real bar first
        now = _utc(14, 1, 0)
        for price, size in ticks:
            acc.on_tick_price(price, now)
            acc.on_tick_size(size)
        acc._on_timer_fire()

        # Emit a synthetic bar (zero ticks)
        acc._on_timer_fire()

        assert len(collected) == 2
        bar = collected[1]

        assert bar["high"] >= max(bar["open"], bar["close"])
        assert bar["low"] <= min(bar["open"], bar["close"])
        assert bar["volume"] >= 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Property 3: Synthetic Bar Invariant
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty3SyntheticBarInvariant:
    """# Feature: live-market-data-feed-bar-aggregator, Property 3: Synthetic Bar Invariant

    For any bar with synthetic == True, volume == 0.0 AND
    open == high == low == close.
    """

    @given(ticks=_tick_sequence_st)
    @settings(max_examples=200)
    def test_property_3_synthetic_invariant(self, ticks: list[tuple[float, float]]) -> None:
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        # Emit a real bar to set prev close
        now = _utc(14, 1, 0)
        for price, size in ticks:
            acc.on_tick_price(price, now)
            acc.on_tick_size(size)
        acc._on_timer_fire()

        # Emit synthetic bar
        acc._on_timer_fire()

        assert len(collected) == 2
        bar = collected[1]

        assert bar["synthetic"] is True
        assert bar["volume"] == 0.0
        assert bar["open"] == bar["high"] == bar["low"] == bar["close"]


# ══════════════════════════════════════════════════════════════════════════════
# Property 7: Placeholder Bar Generation
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty7PlaceholderBarGeneration:
    """# Feature: live-market-data-feed-bar-aggregator, Property 7: Placeholder Bar Generation

    For any zero-tick bar period with a previous bar and within RTH,
    emit placeholder with OHLC=prev close, volume=0.0, synthetic=True.
    """

    @given(prev_close=_price_st)
    @settings(max_examples=200)
    def test_property_7_placeholder_from_prev_close(self, prev_close: float) -> None:
        acc, collected, _ = _make_accumulator(allow_outside_rth=True)
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        # Set up previous bar with known close
        acc.on_tick_price(prev_close, _utc(14, 1, 0))
        acc.on_tick_size(50.0)
        acc._on_timer_fire()

        real_bar = collected[0]
        assert real_bar["close"] == prev_close

        # Zero-tick period → placeholder
        acc._on_timer_fire()

        assert len(collected) == 2
        placeholder = collected[1]

        assert placeholder["synthetic"] is True
        assert placeholder["open"] == prev_close
        assert placeholder["high"] == prev_close
        assert placeholder["low"] == prev_close
        assert placeholder["close"] == prev_close
        assert placeholder["volume"] == 0.0


# ══════════════════════════════════════════════════════════════════════════════
# Property 16: No Placeholder Bars Outside RTH
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty16NoPlaceholderOutsideRTH:
    """# Feature: live-market-data-feed-bar-aggregator, Property 16: No Placeholder Bars Outside RTH

    For any zero-tick bar period outside RTH when allow_outside_rth=False,
    no bar emitted.
    """

    @given(prev_close=_price_st)
    @settings(max_examples=200)
    def test_property_16_no_placeholder_outside_rth(self, prev_close: float) -> None:
        def rth_false(_con_id: int, _utc_now: datetime) -> bool:
            return False

        acc, collected, _ = _make_accumulator(allow_outside_rth=False, is_within_rth=rth_false)
        ts = _utc(14, 0, 0)
        acc._current_bar_timestamp = ts
        acc._started = True

        # Set up previous bar
        acc.on_tick_price(prev_close, _utc(14, 1, 0))
        acc.on_tick_size(50.0)
        acc._on_timer_fire()

        assert len(collected) == 1

        # Zero-tick period, outside RTH → no placeholder
        acc._on_timer_fire()

        assert len(collected) == 1  # still just the one real bar


# ══════════════════════════════════════════════════════════════════════════════
# Property 22: Bar Timestamp Alignment
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty22BarTimestampAlignment:
    """# Feature: live-market-data-feed-bar-aggregator, Property 22: Bar Timestamp Alignment

    For any completed bar, the timestamp is aligned to a clock-rounded
    bar period boundary (divides evenly from midnight UTC).
    """

    @given(
        bar_period=_bar_period_st,
        hour=st.integers(min_value=0, max_value=23),
        minute=st.integers(min_value=0, max_value=59),
        second=st.integers(min_value=0, max_value=59),
    )
    @settings(max_examples=200)
    def test_property_22_timestamp_alignment(
        self,
        bar_period: int,
        hour: int,
        minute: int,
        second: int,
    ) -> None:
        acc, collected, _ = _make_accumulator(bar_period_seconds=bar_period)

        utc_now = _utc(hour, minute, second)
        bar_open = acc._compute_bar_open(utc_now)

        # The bar open must be aligned: seconds since midnight divisible by period
        midnight_seconds = bar_open.hour * 3600 + bar_open.minute * 60 + bar_open.second
        assert midnight_seconds % bar_period == 0, (
            f"Bar open {bar_open} not aligned to {bar_period}s boundary: midnight_seconds={midnight_seconds}"
        )

        # Bar open must be <= utc_now
        assert bar_open <= utc_now

        # Bar open must be within one period of utc_now
        from datetime import timedelta

        assert utc_now - bar_open < timedelta(seconds=bar_period)

        # Microsecond must be zero
        assert bar_open.microsecond == 0

        # Must be UTC-aware
        assert bar_open.tzinfo is not None
