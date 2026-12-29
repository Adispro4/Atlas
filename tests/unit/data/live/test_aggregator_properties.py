# Feature: live-market-data-feed-bar-aggregator
# Property tests for TimeframeAggregator (Properties 4, 5, 6, 21, 23)
"""Property-based tests for TimeframeAggregator correctness invariants.

Each test is tagged with its property number and title from the design
document.  Minimum 100 examples per property, deadline=None (CI profile).
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any, ClassVar

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.const import BAR_PERIOD_SECONDS
from src.core.errors import ConfigurationError
from src.data.live.aggregator import TimeframeAggregator


# ── Shared helpers ────────────────────────────────────────────────────────────


def _utc(hour: int = 14, minute: int = 0, second: int = 0) -> datetime:
    """Shorthand for a UTC-aware datetime on a fixed date."""
    return datetime(2024, 6, 15, hour, minute, second, tzinfo=UTC)


def _make_aggregator(
    *,
    base: str = "5 mins",
    targets: list[str] | None = None,
    rth_minutes: float = 390.0,
) -> tuple[TimeframeAggregator, list[tuple[int, str, dict[str, Any]]], list[tuple[int, str, str]]]:
    """Create a TimeframeAggregator with collecting callbacks."""
    if targets is None:
        targets = ["15 mins"]

    emitted: list[tuple[int, str, dict[str, Any]]] = []
    failures: list[tuple[int, str, str]] = []

    def on_agg(con_id: int, timeframe: str, bar: dict[str, Any]) -> None:
        emitted.append((con_id, timeframe, bar))

    def on_fail(con_id: int, timeframe: str, msg: str) -> None:
        failures.append((con_id, timeframe, msg))

    agg = TimeframeAggregator(
        con_id=1,
        symbol="TEST",
        base_bar_interval=base,
        aggregation_targets=targets,
        rth_session_minutes=rth_minutes,
        on_aggregated_bar=on_agg,
        on_verification_failure=on_fail,
    )
    return agg, emitted, failures


# ── Hypothesis strategies ─────────────────────────────────────────────────────

# Valid OHLCV prices: positive, finite
_price_st = st.floats(min_value=0.01, max_value=10_000.0, allow_nan=False, allow_infinity=False)
_volume_st = st.floats(min_value=0.0, max_value=1_000_000.0, allow_nan=False, allow_infinity=False)


@st.composite
def _valid_ohlcv_bar(
    draw: st.DrawFn,
    *,
    ts: datetime | None = None,
    synthetic: bool = False,
) -> dict[str, Any]:
    """Generate a valid OHLCV bar dict with correct high >= max(o,c), low <= min(o,c)."""
    o = draw(_price_st)
    c = draw(_price_st)
    extra_high = draw(st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False))
    extra_low = draw(st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False))
    h = max(o, c) + extra_high
    lo = max(0.01, min(o, c) - extra_low)
    v = draw(_volume_st) if not synthetic else 0.0

    bar_ts = ts if ts is not None else _utc(14, 0, 0)

    return {
        "type": "bar",
        "con_id": 1,
        "symbol": "TEST",
        "timeframe": "5 mins",
        "timestamp": bar_ts,
        "open": o,
        "high": h,
        "low": lo,
        "close": c,
        "volume": v,
        "synthetic": synthetic,
    }


def _make_bar_at(minute_offset: int, **kwargs: Any) -> dict[str, Any]:
    """Quick helper to make a bar at a specific 5-min offset from 09:30 UTC."""
    base = datetime(2024, 6, 15, 9, 30, 0, tzinfo=UTC)
    ts = base + timedelta(minutes=minute_offset)
    defaults: dict[str, Any] = {
        "type": "bar",
        "con_id": 1,
        "symbol": "TEST",
        "timeframe": "5 mins",
        "timestamp": ts,
        "open": 100.0,
        "high": 105.0,
        "low": 95.0,
        "close": 102.0,
        "volume": 1000.0,
        "synthetic": False,
    }
    defaults.update(kwargs)
    return defaults


# ══════════════════════════════════════════════════════════════════════════════
# Property 4: Aggregation Fold Round-Trip
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty4AggregationFoldRoundTrip:
    """# Feature: live-market-data-feed-bar-aggregator, Property 4: Aggregation Fold Round-Trip

    For any list of N valid OHLCV base bars, the fold produces an aggregated
    bar where open=bars[0].open, high=max(highs), low=min(lows),
    close=bars[-1].close, volume=sum(volumes), and cross-timeframe
    verification passes for all 5 fields with math.isclose(rel_tol=1e-10).
    """

    @given(data=st.data())
    @settings(max_examples=200)
    def test_property_4_fold_round_trip(self, data: st.DataObject) -> None:
        # Generate exactly 3 valid bars for a 15-min aggregation
        bars: list[dict[str, Any]] = []
        for i in range(3):
            bar = data.draw(_valid_ohlcv_bar(ts=_utc(14, i * 5, 0)))
            bars.append(bar)

        agg, emitted, failures = _make_aggregator(targets=["15 mins"])

        for bar in bars:
            agg.on_base_bar(bar)

        assert len(emitted) == 1
        assert len(failures) == 0

        _, _, agg_bar = emitted[0]

        # Verify fold correctness
        assert agg_bar["open"] == bars[0]["open"]
        assert agg_bar["high"] == max(b["high"] for b in bars)
        assert agg_bar["low"] == min(b["low"] for b in bars)
        assert agg_bar["close"] == bars[-1]["close"]
        assert agg_bar["volume"] == pytest.approx(sum(b["volume"] for b in bars))

        # Verify cross-timeframe verification passed (no failures)
        assert len(failures) == 0

        # Explicit isclose check on all 5 fields
        expected_high = max(b["high"] for b in bars)
        expected_low = min(b["low"] for b in bars)
        expected_vol = sum(b["volume"] for b in bars)

        assert math.isclose(agg_bar["open"], bars[0]["open"], rel_tol=1e-10)
        assert math.isclose(agg_bar["high"], expected_high, rel_tol=1e-10)
        assert math.isclose(agg_bar["low"], expected_low, rel_tol=1e-10)
        assert math.isclose(agg_bar["close"], bars[-1]["close"], rel_tol=1e-10)
        if expected_vol > 0.0:
            assert math.isclose(agg_bar["volume"], expected_vol, rel_tol=1e-10)
        else:
            assert agg_bar["volume"] == expected_vol


# ══════════════════════════════════════════════════════════════════════════════
# Property 5: Aggregation Emission Count
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty5AggregationEmissionCount:
    """# Feature: live-market-data-feed-bar-aggregator, Property 5: Aggregation Emission Count

    For any target needing N constituents, feeding K base bars produces
    exactly floor(K / N) aggregated bars.
    """

    @given(k=st.integers(min_value=0, max_value=30))
    @settings(max_examples=200)
    def test_property_5_emission_count(self, k: int) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])
        n = 3  # 15 mins / 5 mins = 3

        for i in range(k):
            bar = _make_bar_at(i * 5)
            agg.on_base_bar(bar)

        expected_count = k // n
        assert len(emitted) == expected_count


# ══════════════════════════════════════════════════════════════════════════════
# Property 6: Synthetic Flag Propagation Through Aggregation
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty6SyntheticFlagPropagation:
    """# Feature: live-market-data-feed-bar-aggregator, Property 6: Synthetic Flag Propagation

    Aggregated synthetic equals all(b.synthetic for b in constituents).
    """

    @given(synthetic_flags=st.lists(st.booleans(), min_size=3, max_size=3))
    @settings(max_examples=200)
    def test_property_6_synthetic_propagation(self, synthetic_flags: list[bool]) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        for i, syn in enumerate(synthetic_flags):
            if syn:
                bar = _make_bar_at(
                    i * 5,
                    synthetic=True,
                    open=100.0,
                    high=100.0,
                    low=100.0,
                    close=100.0,
                    volume=0.0,
                )
            else:
                bar = _make_bar_at(i * 5, synthetic=False)
            agg.on_base_bar(bar)

        assert len(emitted) == 1
        _, _, agg_bar = emitted[0]

        expected_synthetic = all(synthetic_flags)
        assert agg_bar["synthetic"] is expected_synthetic


# ══════════════════════════════════════════════════════════════════════════════
# Property 21: Invalid Bar Rejection by Aggregator
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty21InvalidBarRejection:
    """# Feature: live-market-data-feed-bar-aggregator, Property 21: Invalid Bar Rejection

    For any base bar with NaN, Inf, negative prices, or high < low, the
    aggregator discards it without corrupting the buffer.
    """

    @given(
        invalid_type=st.sampled_from(["nan_open", "nan_high", "inf_low", "inf_close", "negative", "high_lt_low"]),
    )
    @settings(max_examples=200)
    def test_property_21_invalid_bar_rejection(self, invalid_type: str) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        # Feed 1 valid bar first
        agg.on_base_bar(_make_bar_at(0))

        # Feed 1 invalid bar — should be discarded
        invalid_bar = _make_bar_at(5)
        if invalid_type == "nan_open":
            invalid_bar["open"] = float("nan")
        elif invalid_type == "nan_high":
            invalid_bar["high"] = float("nan")
        elif invalid_type == "inf_low":
            invalid_bar["low"] = float("inf")
        elif invalid_type == "inf_close":
            invalid_bar["close"] = float("inf")
        elif invalid_type == "negative":
            invalid_bar["open"] = -1.0
        elif invalid_type == "high_lt_low":
            invalid_bar["high"] = 90.0
            invalid_bar["low"] = 100.0

        agg.on_base_bar(invalid_bar)

        # Buffer should have exactly 1 bar (the valid one), not 2
        assert len(agg._buffers["15 mins"]) == 1

        # Feed 2 more valid bars to complete aggregation
        agg.on_base_bar(_make_bar_at(10))
        agg.on_base_bar(_make_bar_at(15))

        # Should have emitted 1 aggregated bar from the 3 valid ones
        assert len(emitted) == 1


# ══════════════════════════════════════════════════════════════════════════════
# Property 23: Constituent Count Validation at Init
# ══════════════════════════════════════════════════════════════════════════════


class TestProperty23ConstituentCountValidation:
    """# Feature: live-market-data-feed-bar-aggregator, Property 23: Constituent Count Validation

    For any target that is not an exact integer multiple of the base,
    ConfigurationError is raised at init.
    """

    # Generate pairs of (base, target) where target is NOT an exact multiple of base.
    # We pick from real VALID_BAR_SIZES pairs that are known non-multiples.
    _NON_MULTIPLE_PAIRS: ClassVar[list[tuple[str, str]]] = [
        ("3 mins", "5 mins"),  # 300 / 180 = 1.666
        ("3 mins", "10 mins"),  # 600 / 180 = 3.333
        ("10 mins", "15 mins"),  # 900 / 600 = 1.5
        ("20 mins", "30 mins"),  # 1800 / 1200 = 1.5
        ("3 mins", "1 hour"),  # 3600 / 180 = 20 -> actually exact! skip
    ]

    @given(pair_idx=st.sampled_from(list(range(4))))  # indices 0-3 are non-exact
    @settings(max_examples=100)
    def test_property_23_non_multiple_raises(self, pair_idx: int) -> None:
        base, target = self._NON_MULTIPLE_PAIRS[pair_idx]

        # Verify this pair is indeed non-exact
        base_period = BAR_PERIOD_SECONDS[base]
        target_period = BAR_PERIOD_SECONDS[target]
        assert target_period % base_period != 0, (
            f"Pair ({base}, {target}) is actually an exact multiple — remove from _NON_MULTIPLE_PAIRS"
        )

        with pytest.raises(ConfigurationError):
            _make_aggregator(base=base, targets=[target])
