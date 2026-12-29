# Feature: live-market-data-feed-bar-aggregator
# Task 3.5: Unit tests for TimeframeAggregator
"""Unit tests for TimeframeAggregator — multi-timeframe OHLCV fold and verification."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from unittest.mock import MagicMock

import pytest

from src.core.errors import ConfigurationError
from src.data.live.aggregator import TimeframeAggregator


# ── Shared helpers ────────────────────────────────────────────────────────────


def _utc(hour: int = 14, minute: int = 0, second: int = 0) -> datetime:
    """Shorthand for a UTC-aware datetime on a fixed date."""
    return datetime(2024, 6, 15, hour, minute, second, tzinfo=UTC)


def _make_bar(
    *,
    ts: datetime,
    o: float = 100.0,
    h: float = 105.0,
    lo: float = 95.0,
    c: float = 102.0,
    v: float = 1000.0,
    synthetic: bool = False,
) -> dict[str, Any]:
    """Create a valid bar dict for testing."""
    return {
        "type": "bar",
        "con_id": 1,
        "symbol": "TEST",
        "timeframe": "5 mins",
        "timestamp": ts,
        "open": o,
        "high": h,
        "low": lo,
        "close": c,
        "volume": v,
        "synthetic": synthetic,
    }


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


# ══════════════════════════════════════════════════════════════════════════════
# Constructor validation
# ══════════════════════════════════════════════════════════════════════════════


class TestConstructorValidation:
    """Constructor validates targets in VALID_BAR_SIZES and exact multiples."""

    def test_invalid_target_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="not in VALID_BAR_SIZES"):
            _make_aggregator(targets=["7 mins"])

    def test_invalid_base_raises_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError, match="not in VALID_BAR_SIZES"):
            TimeframeAggregator(
                con_id=1,
                symbol="TEST",
                base_bar_interval="7 mins",
                aggregation_targets=["15 mins"],
                rth_session_minutes=390.0,
                on_aggregated_bar=MagicMock(),
                on_verification_failure=MagicMock(),
            )

    def test_non_multiple_target_raises_configuration_error(self) -> None:
        """e.g. base=5 mins (300s), target=2 hours (7200s) — 7200/300=24, OK.
        But base=5 mins, target=8 hours (28800s) — 28800/300=96, also OK.
        Use base=3 mins (180s), target=5 mins (300s) — 300/180 not integer → error.
        """
        with pytest.raises(ConfigurationError, match="not an exact integer multiple"):
            _make_aggregator(base="3 mins", targets=["5 mins"])

    def test_daily_non_multiple_raises_configuration_error(self) -> None:
        """RTH 390 minutes / 7 min per bar = 55.71 → not integer → error."""
        # base = "3 mins" (3 minutes per bar), RTH = 390 → 390/3 = 130 → OK
        # We need a non-divisible combo: RTH=391, base=5 mins → 391/5 = 78.2 → error
        with pytest.raises(ConfigurationError, match="not an exact integer multiple"):
            _make_aggregator(base="5 mins", targets=["1 day"], rth_minutes=391.0)


# ══════════════════════════════════════════════════════════════════════════════
# Constituent count computation
# ══════════════════════════════════════════════════════════════════════════════


class TestConstituentCounts:
    """Constituent count computation for 5-min base."""

    def test_15min_needs_3(self) -> None:
        agg, _, _ = _make_aggregator(targets=["15 mins"])
        assert agg._constituents_needed["15 mins"] == 3

    def test_1hour_needs_12(self) -> None:
        agg, _, _ = _make_aggregator(targets=["1 hour"])
        assert agg._constituents_needed["1 hour"] == 12

    def test_4hour_needs_48(self) -> None:
        agg, _, _ = _make_aggregator(targets=["4 hours"])
        assert agg._constituents_needed["4 hours"] == 48

    def test_daily_needs_78(self) -> None:
        """390 RTH minutes / 5 min per bar = 78."""
        agg, _, _ = _make_aggregator(targets=["1 day"], rth_minutes=390.0)
        assert agg._constituents_needed["1 day"] == 78


# ══════════════════════════════════════════════════════════════════════════════
# Aggregation — exactly N bars → 1 aggregated bar
# ══════════════════════════════════════════════════════════════════════════════


class TestAggregation:
    """Feeding exactly N base bars produces 1 aggregated bar with correct fold."""

    def test_3_bars_produce_1_15min_bar(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bars = [
            _make_bar(ts=_utc(14, 0), o=100.0, h=105.0, lo=98.0, c=103.0, v=500.0),
            _make_bar(ts=_utc(14, 5), o=103.0, h=110.0, lo=101.0, c=108.0, v=600.0),
            _make_bar(ts=_utc(14, 10), o=108.0, h=112.0, lo=106.0, c=109.0, v=400.0),
        ]

        for bar in bars:
            agg.on_base_bar(bar)

        assert len(emitted) == 1
        _, tf, agg_bar = emitted[0]
        assert tf == "15 mins"
        assert agg_bar["open"] == 100.0
        assert agg_bar["high"] == 112.0
        assert agg_bar["low"] == 98.0
        assert agg_bar["close"] == 109.0
        assert agg_bar["volume"] == pytest.approx(1500.0)

    def test_n_minus_1_bars_produce_zero_aggregated(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bars = [
            _make_bar(ts=_utc(14, 0)),
            _make_bar(ts=_utc(14, 5)),
        ]

        for bar in bars:
            agg.on_base_bar(bar)

        assert len(emitted) == 0

    def test_2n_bars_produce_2_aggregated(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        for i in range(6):
            bar = _make_bar(ts=_utc(14, i * 5))
            agg.on_base_bar(bar)

        assert len(emitted) == 2

    def test_aggregated_timestamp_equals_first_constituent(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bars = [
            _make_bar(ts=_utc(14, 0)),
            _make_bar(ts=_utc(14, 5)),
            _make_bar(ts=_utc(14, 10)),
        ]

        for bar in bars:
            agg.on_base_bar(bar)

        _, _, agg_bar = emitted[0]
        assert agg_bar["timestamp"] == _utc(14, 0)


# ══════════════════════════════════════════════════════════════════════════════
# Synthetic flag propagation
# ══════════════════════════════════════════════════════════════════════════════


class TestSyntheticPropagation:
    """Aggregated synthetic = all(constituent.synthetic)."""

    def test_all_synthetic_produces_synthetic_aggregated(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        for i in range(3):
            bar = _make_bar(ts=_utc(14, i * 5), synthetic=True, o=100.0, h=100.0, lo=100.0, c=100.0, v=0.0)
            agg.on_base_bar(bar)

        _, _, agg_bar = emitted[0]
        assert agg_bar["synthetic"] is True

    def test_one_real_produces_non_synthetic_aggregated(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        agg.on_base_bar(_make_bar(ts=_utc(14, 0), synthetic=False))
        agg.on_base_bar(_make_bar(ts=_utc(14, 5), synthetic=True, o=102.0, h=102.0, lo=102.0, c=102.0, v=0.0))
        agg.on_base_bar(_make_bar(ts=_utc(14, 10), synthetic=True, o=102.0, h=102.0, lo=102.0, c=102.0, v=0.0))

        _, _, agg_bar = emitted[0]
        assert agg_bar["synthetic"] is False


# ══════════════════════════════════════════════════════════════════════════════
# Base-equals-target passthrough
# ══════════════════════════════════════════════════════════════════════════════


class TestBaseEqualsTargetPassthrough:
    """When target matches base, bars pass through directly without buffering."""

    def test_passthrough(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["5 mins"])

        bar = _make_bar(ts=_utc(14, 0))
        agg.on_base_bar(bar)

        assert len(emitted) == 1
        _, tf, emitted_bar = emitted[0]
        assert tf == "5 mins"
        assert emitted_bar is bar  # same object, no copy


# ══════════════════════════════════════════════════════════════════════════════
# Cross-timeframe verification
# ══════════════════════════════════════════════════════════════════════════════


class TestCrossTimeframeVerification:
    """Verification passes with math.isclose(rel_tol=1e-10)."""

    def test_verification_passes_for_normal_fold(self) -> None:
        agg, emitted, failures = _make_aggregator(targets=["15 mins"])

        bars = [
            _make_bar(ts=_utc(14, 0), o=100.0, h=110.0, lo=90.0, c=105.0, v=500.0),
            _make_bar(ts=_utc(14, 5), o=105.0, h=115.0, lo=100.0, c=112.0, v=600.0),
            _make_bar(ts=_utc(14, 10), o=112.0, h=120.0, lo=108.0, c=118.0, v=400.0),
        ]

        for bar in bars:
            agg.on_base_bar(bar)

        assert len(emitted) == 1
        assert len(failures) == 0

    def test_verification_failure_triggers_re_aggregation_and_callback(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Monkey-patch _fold to return corrupted data, triggering 2 failures."""
        agg, emitted, failures = _make_aggregator(targets=["15 mins"])

        call_count = 0
        original_fold = agg._fold

        def corrupted_fold(constituents: list[dict[str, Any]]) -> dict[str, Any]:
            nonlocal call_count
            call_count += 1
            result = original_fold(constituents)
            # Corrupt the open field to force verification failure
            result["open"] = result["open"] + 999.0
            return result

        agg._fold = corrupted_fold  # type: ignore[assignment]

        bars = [
            _make_bar(ts=_utc(14, 0)),
            _make_bar(ts=_utc(14, 5)),
            _make_bar(ts=_utc(14, 10)),
        ]

        with caplog.at_level(logging.CRITICAL):
            for bar in bars:
                agg.on_base_bar(bar)

        # _fold called twice: first attempt + re-aggregation
        assert call_count == 2
        assert len(emitted) == 0
        assert len(failures) == 1
        assert "re-aggregation failed" in failures[0][2].lower()
        assert "FAILED" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# Invalid bar rejection
# ══════════════════════════════════════════════════════════════════════════════


class TestInvalidBarRejection:
    """Bars with NaN, Inf, negative, or high < low are discarded with WARNING."""

    def test_nan_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bar = _make_bar(ts=_utc(14, 0), o=float("nan"))
        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(bar)

        assert len(emitted) == 0
        assert "Invalid bar" in caplog.text

    def test_inf_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bar = _make_bar(ts=_utc(14, 0), h=float("inf"))
        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(bar)

        assert len(emitted) == 0

    def test_negative_price_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bar = _make_bar(ts=_utc(14, 0), lo=-1.0, o=100.0, h=105.0, c=102.0)
        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(bar)

        assert len(emitted) == 0

    def test_high_less_than_low_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bar = _make_bar(ts=_utc(14, 0), h=90.0, lo=100.0, o=95.0, c=95.0)
        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(bar)

        assert len(emitted) == 0
        assert "high" in caplog.text.lower() and "low" in caplog.text.lower()

    def test_invalid_bar_does_not_corrupt_buffer(self) -> None:
        """Invalid bar discarded, subsequent valid bars still accumulate correctly."""
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        # 1 valid, 1 invalid, 2 more valid = 3 valid total → 1 aggregated
        agg.on_base_bar(_make_bar(ts=_utc(14, 0)))
        agg.on_base_bar(_make_bar(ts=_utc(14, 5), o=float("nan")))  # invalid, discarded
        agg.on_base_bar(_make_bar(ts=_utc(14, 10)))
        agg.on_base_bar(_make_bar(ts=_utc(14, 15)))

        assert len(emitted) == 1


# ══════════════════════════════════════════════════════════════════════════════
# Out-of-order bar rejection
# ══════════════════════════════════════════════════════════════════════════════


class TestOutOfOrderRejection:
    """Out-of-order bars are discarded with WARNING."""

    def test_out_of_order_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        agg.on_base_bar(_make_bar(ts=_utc(14, 5)))

        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(_make_bar(ts=_utc(14, 0)))  # earlier timestamp → discard

        assert "Out-of-order" in caplog.text

    def test_duplicate_timestamp_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        agg.on_base_bar(_make_bar(ts=_utc(14, 0)))

        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(_make_bar(ts=_utc(14, 0)))  # same timestamp → discard

        assert "Out-of-order" in caplog.text


# ══════════════════════════════════════════════════════════════════════════════
# reset_buffers()
# ══════════════════════════════════════════════════════════════════════════════


class TestResetBuffers:
    """reset_buffers() clears all aggregation state."""

    def test_reset_clears_buffers(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        # Feed 2 bars (not enough for emission)
        agg.on_base_bar(_make_bar(ts=_utc(14, 0)))
        agg.on_base_bar(_make_bar(ts=_utc(14, 5)))

        assert len(agg._buffers["15 mins"]) == 2

        agg.reset_buffers()

        assert len(agg._buffers["15 mins"]) == 0
        assert len(agg._last_bar_timestamp) == 0


# ══════════════════════════════════════════════════════════════════════════════
# is_daily_bar_in_progress
# ══════════════════════════════════════════════════════════════════════════════


class TestIsDailyBarInProgress:
    """is_daily_bar_in_progress tracks daily buffer state."""

    def test_false_when_no_daily_target(self) -> None:
        agg, _, _ = _make_aggregator(targets=["15 mins"])
        assert agg.is_daily_bar_in_progress is False

    def test_false_when_daily_buffer_empty(self) -> None:
        agg, _, _ = _make_aggregator(targets=["1 day"])
        assert agg.is_daily_bar_in_progress is False

    def test_true_when_daily_buffer_has_bars(self) -> None:
        agg, _, _ = _make_aggregator(targets=["1 day"])

        agg.on_base_bar(_make_bar(ts=_utc(14, 0)))

        assert agg.is_daily_bar_in_progress is True


# ══════════════════════════════════════════════════════════════════════════════
# Multiple targets simultaneously
# ══════════════════════════════════════════════════════════════════════════════


class TestMultipleTargets:
    """Aggregator handles multiple targets in one pass."""

    def test_15min_and_1hour_targets(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins", "1 hour"])

        # Feed 12 bars (= 4 x 15-min, = 1 x 1-hour)
        for i in range(12):
            agg.on_base_bar(_make_bar(ts=_utc(14, i * 5)))

        # Count emissions per timeframe
        by_tf: dict[str, int] = {}
        for _, tf, _ in emitted:
            by_tf[tf] = by_tf.get(tf, 0) + 1

        assert by_tf["15 mins"] == 4
        assert by_tf["1 hour"] == 1


# ══════════════════════════════════════════════════════════════════════════════
# OHLCV fold correctness
# ══════════════════════════════════════════════════════════════════════════════


class TestOHLCVFoldCorrectness:
    """Aggregated OHLCV matches deterministic fold rules exactly."""

    def test_fold_open_is_first_open(self) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bars = [
            _make_bar(ts=_utc(14, 0), o=100.0, h=110.0, lo=95.0, c=105.0, v=100.0),
            _make_bar(ts=_utc(14, 5), o=105.0, h=115.0, lo=100.0, c=112.0, v=200.0),
            _make_bar(ts=_utc(14, 10), o=112.0, h=120.0, lo=108.0, c=118.0, v=300.0),
        ]
        for bar in bars:
            agg.on_base_bar(bar)

        _, _, agg_bar = emitted[0]
        assert agg_bar["open"] == 100.0
        assert agg_bar["high"] == 120.0
        assert agg_bar["low"] == 95.0
        assert agg_bar["close"] == 118.0
        assert agg_bar["volume"] == pytest.approx(600.0)


# ══════════════════════════════════════════════════════════════════════════════
# Negative volume bar rejected
# ══════════════════════════════════════════════════════════════════════════════


class TestNegativeVolumeRejection:
    """Bar with negative volume is rejected."""

    def test_negative_volume_discarded(self, caplog: pytest.LogCaptureFixture) -> None:
        agg, emitted, _ = _make_aggregator(targets=["15 mins"])

        bar = _make_bar(ts=_utc(14, 0), v=-100.0)
        with caplog.at_level(logging.WARNING):
            agg.on_base_bar(bar)

        assert len(emitted) == 0
        assert "volume" in caplog.text.lower()
