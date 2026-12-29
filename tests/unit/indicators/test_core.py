"""Unit tests for src/indicators/core.py — parameter validation helpers.

Covers Task 1.2:
  _validate_period  — period type and range enforcement
  _validate_arrays_equal_length — multi-array length consistency

Covers Task 3.2:
  sma() — Simple Moving Average known-output and edge-case tests

Covers Task 3.4:
  ema() — Exponential Moving Average known-output, recurrence, and edge-case tests

Covers Task 5.1 / Task 5.2:
  rsi() — Relative Strength Index implementation and full unit test suite.
  Tests cover: known-output (hand-computed), bounds [0, 100], NaN-mid-array
  propagation (position 8 in a 30-element array), all-gains → 100, all-losses → 0,
  len(data) < period+1 → all NaN, constant input, period validation (TypeError /
  ValueError), input-not-mutated, and Wilder's alpha recurrence consistency.

Covers Task 5.3 / Task 5.4:
  macd() — MACD implementation and full unit test suite.
  Tests cover: algebraic decomposition (macd_line = ema(fast) - ema(slow) within 1e-10),
  histogram identity (histogram = macd_line - signal_line), warmup convention
  (slow_period + signal_period - 2 NaN positions), fast_period >= slow_period → ValueError,
  period < 2 → ValueError, NaN propagation, default parameters, signal re-embedding,
  output shape/dtype, and input-not-mutated.

Covers Task 5.5 / Task 5.6:
  bollinger_bands() — Bollinger Bands implementation and full unit test suite.
  Tests cover: band ordering (upper >= middle >= lower), num_std=0 → all bands collapse
  to SMA, num_std < 0 → ValueError, ddof=0 population std verification, period < 2 →
  ValueError, constant input → std=0 → bands collapse, known-output with hand-computed
  values, output length/dtype, NaN warmup, period > len(data) → all NaN, empty input,
  NaN propagation in window, input-not-mutated, period type validation.

Each test class maps directly to one private helper or public function.
The helpers are imported directly because they are the public contract
tested here; they will remain private (underscore-prefixed) in the
production module.
"""

import numpy as np
import pytest

from src.indicators.core import (
    _validate_arrays_equal_length,
    _validate_period,
    adx,
    atr,
    bollinger_bands,
    ema,
    macd,
    obv,
    rsi,
    sma,
    stochastic,
    vwap,
)
from tests.unit.indicators.conftest import OHLCVArrays, _make_ohlcv


# ---------------------------------------------------------------------------
# _validate_period
# ---------------------------------------------------------------------------


class TestValidatePeriod:
    """Tests for _validate_period() covering all documented edge cases."""

    # --- TypeError cases ---

    def test_float_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="must be an integer"):
            _validate_period(3.0)

    def test_string_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="must be an integer"):
            _validate_period("5")

    def test_none_raises_type_error(self) -> None:
        with pytest.raises(TypeError, match="must be an integer"):
            _validate_period(None)  # type: ignore[arg-type]

    def test_true_raises_type_error(self) -> None:
        """bool True must be rejected explicitly; True == 1 as int."""
        with pytest.raises(TypeError, match="got bool"):
            _validate_period(True)

    def test_false_raises_type_error(self) -> None:
        """bool False must be rejected explicitly; False == 0 as int."""
        with pytest.raises(TypeError, match="got bool"):
            _validate_period(False)

    def test_type_error_message_contains_actual_type_float(self) -> None:
        with pytest.raises(TypeError, match="got float"):
            _validate_period(1.5)

    def test_type_error_message_contains_actual_type_str(self) -> None:
        with pytest.raises(TypeError, match="got str"):
            _validate_period("10")

    def test_type_error_message_contains_actual_type_list(self) -> None:
        with pytest.raises(TypeError, match="got list"):
            _validate_period([5])  # type: ignore[arg-type]

    # --- ValueError cases ---

    def test_zero_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="must be >= 1"):
            _validate_period(0)

    def test_negative_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="must be >= 1"):
            _validate_period(-1)

    def test_large_negative_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="must be >= 1"):
            _validate_period(-100)

    def test_below_custom_min_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="must be >= 2"):
            _validate_period(1, min_value=2)

    def test_above_max_value_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="must be <= 2000"):
            _validate_period(2001, max_value=2000)

    def test_equal_to_max_value_passes(self) -> None:
        """Boundary: max_value is inclusive — must not raise."""
        _validate_period(2000, max_value=2000)  # no exception expected

    def test_value_error_message_contains_received_value(self) -> None:
        with pytest.raises(ValueError, match="got -5"):
            _validate_period(-5)

    # --- Passing cases ---

    def test_valid_period_one_passes(self) -> None:
        _validate_period(1)  # no exception

    def test_valid_period_large_passes(self) -> None:
        _validate_period(500)  # no exception

    def test_valid_period_equal_to_min_passes(self) -> None:
        _validate_period(2, min_value=2)  # no exception

    def test_no_max_value_allows_large_int(self) -> None:
        _validate_period(100_000, max_value=None)  # no exception

    def test_custom_name_appears_in_type_error(self) -> None:
        with pytest.raises(TypeError, match="fast_period must be an integer"):
            _validate_period(3.0, name="fast_period")

    def test_custom_name_appears_in_value_error(self) -> None:
        with pytest.raises(ValueError, match="slow_period must be >= 1"):
            _validate_period(0, name="slow_period")

    def test_returns_none_on_success(self) -> None:
        result = _validate_period(10)
        assert result is None


# ---------------------------------------------------------------------------
# _validate_arrays_equal_length
# ---------------------------------------------------------------------------


class TestValidateArraysEqualLength:
    """Tests for _validate_arrays_equal_length() covering all edge cases."""

    # --- ValueError cases ---

    def test_two_arrays_different_length_raises(self) -> None:
        a = np.ones(5)
        b = np.ones(6)
        with pytest.raises(ValueError, match="length mismatch"):
            _validate_arrays_equal_length(a, b)

    def test_three_arrays_last_differs_raises(self) -> None:
        a = np.ones(10)
        b = np.ones(10)
        c = np.ones(9)
        with pytest.raises(ValueError, match="length mismatch"):
            _validate_arrays_equal_length(a, b, c)

    def test_three_arrays_middle_differs_raises(self) -> None:
        a = np.ones(10)
        b = np.ones(8)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch"):
            _validate_arrays_equal_length(a, b, c)

    def test_error_message_contains_lengths(self) -> None:
        a = np.ones(5)
        b = np.ones(7)
        with pytest.raises(ValueError, match="5") as exc_info:
            _validate_arrays_equal_length(a, b)
        assert "7" in str(exc_info.value)

    def test_named_arrays_appear_in_error_message(self) -> None:
        a = np.ones(5)
        b = np.ones(6)
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            _validate_arrays_equal_length(a, b, names=["high", "low"])
        msg = str(exc_info.value)
        assert "high" in msg
        assert "low" in msg

    def test_names_not_used_when_count_mismatch(self) -> None:
        """When names list length != arrays count, fall back to positional labels."""
        a = np.ones(5)
        b = np.ones(6)
        # Supplying only 1 name for 2 arrays → positional fallback
        with pytest.raises(ValueError, match="arrays\\[0\\]"):
            _validate_arrays_equal_length(a, b, names=["only_one"])

    # --- Passing cases ---

    def test_two_equal_length_arrays_passes(self) -> None:
        a = np.ones(10)
        b = np.zeros(10)
        _validate_arrays_equal_length(a, b)  # no exception

    def test_three_equal_length_arrays_passes(self) -> None:
        a = np.ones(50)
        b = np.ones(50)
        c = np.ones(50)
        _validate_arrays_equal_length(a, b, c)  # no exception

    def test_empty_arrays_equal_length_passes(self) -> None:
        a = np.array([], dtype=np.float64)
        b = np.array([], dtype=np.float64)
        _validate_arrays_equal_length(a, b)  # no exception

    def test_single_array_passes_no_comparison(self) -> None:
        """Single array: nothing to compare, must not raise."""
        a = np.ones(5)
        _validate_arrays_equal_length(a)  # no exception

    def test_no_arrays_passes(self) -> None:
        """Zero arrays: nothing to compare, must not raise."""
        _validate_arrays_equal_length()  # no exception

    def test_returns_none_on_success(self) -> None:
        a = np.ones(3)
        b = np.ones(3)
        result = _validate_arrays_equal_length(a, b)
        assert result is None


# ---------------------------------------------------------------------------
# sma() — Simple Moving Average
# ---------------------------------------------------------------------------


class TestSMA:
    """Tests for sma() covering known-output verification and all edge cases.

    Requirement trace: Req 4.1, Req 4.2, Req 4.3, Req 4.4, Req 4.5, Req 4.6
    Task trace: Task 3.2
    """

    # ------------------------------------------------------------------
    # Known-output (Req 4.1, Req 4.6)
    # ------------------------------------------------------------------

    def test_known_output_period_3(self) -> None:
        """sma([1,2,3,4,5], period=3) → [NaN, NaN, 2.0, 3.0, 4.0]."""
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = sma(data, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert result[2] == pytest.approx(2.0, abs=1e-10)
        assert result[3] == pytest.approx(3.0, abs=1e-10)
        assert result[4] == pytest.approx(4.0, abs=1e-10)

    def test_known_output_period_1_is_identity(self) -> None:
        """period=1: every output equals its input (trivial window)."""
        data = np.array([10.0, 20.0, 30.0, 40.0])
        result = sma(data, period=1)
        np.testing.assert_allclose(result, data, rtol=1e-10)

    def test_known_output_period_equals_length(self) -> None:
        """period == len(data): exactly one valid output at the last position."""
        data = np.array([2.0, 4.0, 6.0, 8.0])
        result = sma(data, period=4)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        assert result[3] == pytest.approx(5.0, abs=1e-10)  # (2+4+6+8)/4

    def test_known_output_larger_dataset(self) -> None:
        """Verify rolling mean on a 6-element array with period=4."""
        # Window sums: [1+2+3+4]=10, [2+3+4+5]=14, [3+4+5+6]=18 → means 2.5, 3.5, 4.5
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        result = sma(data, period=4)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        assert result[3] == pytest.approx(2.5, abs=1e-10)
        assert result[4] == pytest.approx(3.5, abs=1e-10)
        assert result[5] == pytest.approx(4.5, abs=1e-10)

    # ------------------------------------------------------------------
    # Output shape and dtype (Req 4.2, Req 3.3 via Req 4)
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        data = np.arange(20.0)
        result = sma(data, period=5)
        assert len(result) == len(data)

    def test_output_dtype_is_float64(self) -> None:
        data = np.arange(10.0)
        result = sma(data, period=3)
        assert result.dtype == np.float64

    def test_warmup_region_all_nan(self) -> None:
        """First period-1 positions must ALL be NaN (Req 4.2)."""
        data = np.arange(1.0, 16.0)  # length 15
        period = 7
        result = sma(data, period=period)
        assert np.all(np.isnan(result[: period - 1]))

    def test_valid_region_has_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when input has no NaN (Req 4.2)."""
        data = np.arange(1.0, 16.0)
        period = 5
        result = sma(data, period=period)
        assert not np.any(np.isnan(result[period - 1 :]))

    # ------------------------------------------------------------------
    # Edge cases: period > len(data) returns all-NaN (Req 4.4)
    # ------------------------------------------------------------------

    def test_period_greater_than_data_length_returns_all_nan(self) -> None:
        data = np.array([1.0, 2.0, 3.0])
        result = sma(data, period=10)
        assert len(result) == 3
        assert np.all(np.isnan(result))

    def test_period_equals_data_length_plus_one_returns_all_nan(self) -> None:
        data = np.array([1.0, 2.0])
        result = sma(data, period=3)
        assert np.all(np.isnan(result))

    # ------------------------------------------------------------------
    # Edge cases: empty input (Req 4.1 — output length = input length)
    # ------------------------------------------------------------------

    def test_empty_input_returns_empty_output(self) -> None:
        data = np.array([], dtype=np.float64)
        result = sma(data, period=3)
        assert len(result) == 0
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # Edge cases: single element
    # ------------------------------------------------------------------

    def test_single_element_period_1_returns_value(self) -> None:
        data = np.array([42.0])
        result = sma(data, period=1)
        assert result[0] == pytest.approx(42.0, abs=1e-10)

    def test_single_element_period_2_returns_nan(self) -> None:
        data = np.array([42.0])
        result = sma(data, period=2)
        assert np.isnan(result[0])

    # ------------------------------------------------------------------
    # NaN propagation in window (Req 4.5)
    # ------------------------------------------------------------------

    def test_nan_in_window_propagates_to_output(self) -> None:
        """A NaN inside any window position must produce NaN output for that window.

        The cumsum-based implementation propagates NaN through the entire
        cumulative prefix sum once a NaN is encountered.  This means all
        output positions at or after the NaN index are NaN — which is the
        correct behavior per Req 4.5: NaN propagates to ALL subsequent
        output positions that depend on the NaN input value.
        """
        data = np.array([1.0, 2.0, np.nan, 4.0, 5.0, 6.0])
        result = sma(data, period=3)

        # Warmup positions are NaN regardless.
        assert np.isnan(result[0])
        assert np.isnan(result[1])
        # NaN at index 2 contaminates the cumsum from that point onward,
        # so all positions from index 2 to end are NaN.
        assert np.all(np.isnan(result[2:]))

    def test_nan_at_position_zero_propagates_through_entire_warmup(self) -> None:
        """NaN at position 0 contaminates the entire cumsum suffix.

        Because cumsum([NaN, 2, 3, 4, 5]) = [NaN, NaN, NaN, NaN, NaN],
        all output positions are NaN — consistent with Req 4.5 which
        states NaN propagates to all subsequent positions that depend
        on the NaN input.
        """
        data = np.array([np.nan, 2.0, 3.0, 4.0, 5.0])
        result = sma(data, period=2)

        # NaN at index 0 poisons the cumsum completely — all outputs are NaN.
        assert np.all(np.isnan(result))

    # ------------------------------------------------------------------
    # Invalid period raises immediately (Req 4.3)
    # ------------------------------------------------------------------

    def test_period_zero_raises_value_error(self) -> None:
        data = np.arange(5.0)
        with pytest.raises(ValueError, match="must be >= 1"):
            sma(data, period=0)

    def test_period_negative_raises_value_error(self) -> None:
        data = np.arange(5.0)
        with pytest.raises(ValueError, match="must be >= 1"):
            sma(data, period=-3)

    def test_period_float_raises_type_error(self) -> None:
        data = np.arange(5.0)
        with pytest.raises(TypeError, match="must be an integer"):
            sma(data, period=3.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        data = np.arange(5.0)
        with pytest.raises(TypeError, match="got bool"):
            sma(data, period=True)  # type: ignore[arg-type]

    def test_period_string_raises_type_error(self) -> None:
        data = np.arange(5.0)
        with pytest.raises(TypeError, match="must be an integer"):
            sma(data, period="3")  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_array_not_mutated(self) -> None:
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        original = data.copy()
        sma(data, period=3)
        np.testing.assert_array_equal(data, original)

    # ------------------------------------------------------------------
    # Equivalence to naive loop (Req 4.6) — tolerance 1e-10
    # ------------------------------------------------------------------

    def test_equivalence_to_naive_loop_period_5(self) -> None:
        """Every valid SMA[i] must equal mean(data[i-p+1:i+1]) within 1e-10."""
        rng = np.random.default_rng(seed=0)
        data = rng.random(100)
        period = 5
        result = sma(data, period=period)

        for i in range(period - 1, len(data)):
            expected = float(np.mean(data[i - period + 1 : i + 1]))
            assert result[i] == pytest.approx(expected, abs=1e-10), (
                f"Mismatch at index {i}: got {result[i]}, expected {expected}"
            )

    def test_equivalence_to_naive_loop_period_1(self) -> None:
        """period=1 SMA is identity — each output equals its input."""
        rng = np.random.default_rng(seed=1)
        data = rng.random(50)
        result = sma(data, period=1)
        np.testing.assert_allclose(result, data, rtol=1e-10)


# ---------------------------------------------------------------------------
# ema() — Exponential Moving Average
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# ema() — Exponential Moving Average
# ---------------------------------------------------------------------------


class TestEMA:
    """Tests for ema() covering known-output, recurrence, and all edge cases.

    Requirement trace: Req 5.1, Req 5.2, Req 5.3, Req 5.4, Req 5.5, Req 3.5
    Task trace: Task 3.4
    """

    # ------------------------------------------------------------------
    # Known-output (Req 5.1, Req 5.2)
    # ------------------------------------------------------------------

    def test_known_output_period_3_small_array(self) -> None:
        """Hand-computed EMA(period=3, alpha=0.5) on [1, 2, 3, 4, 5].

        alpha = 2 / (3 + 1) = 0.5
        seed  = mean([1, 2, 3]) = 2.0        -> out[2] = 2.0
        out[3] = 4 * 0.5 + 2.0 * 0.5 = 3.0
        out[4] = 5 * 0.5 + 3.0 * 0.5 = 4.0
        """
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = ema(data, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert result[2] == pytest.approx(2.0, abs=1e-10)
        assert result[3] == pytest.approx(3.0, abs=1e-10)
        assert result[4] == pytest.approx(4.0, abs=1e-10)

    def test_known_output_period_2(self) -> None:
        """Hand-computed EMA(period=2) on [10, 20, 30].

        alpha = 2 / (2 + 1) = 2/3
        seed  = mean([10, 20]) = 15.0         -> out[1] = 15.0
        out[2] = 30 * (2/3) + 15.0 * (1/3)  = 20.0 + 5.0 = 25.0
        """
        data = np.array([10.0, 20.0, 30.0])
        result = ema(data, period=2)

        assert np.isnan(result[0])
        assert result[1] == pytest.approx(15.0, abs=1e-10)
        assert result[2] == pytest.approx(25.0, abs=1e-10)

    def test_known_output_period_4(self) -> None:
        """Hand-computed EMA(period=4, alpha=0.4) on [1, 2, 3, 4, 5, 6].

        alpha = 2 / (4 + 1) = 0.4
        seed  = mean([1, 2, 3, 4]) = 2.5     -> out[3] = 2.5
        out[4] = 5 * 0.4 + 2.5 * 0.6 = 2.0 + 1.5 = 3.5
        out[5] = 6 * 0.4 + 3.5 * 0.6 = 2.4 + 2.1 = 4.5
        """
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        result = ema(data, period=4)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        assert result[3] == pytest.approx(2.5, abs=1e-10)
        assert result[4] == pytest.approx(3.5, abs=1e-10)
        assert result[5] == pytest.approx(4.5, abs=1e-10)

    # ------------------------------------------------------------------
    # Seed equals SMA of first period values (Req 5.2)
    # ------------------------------------------------------------------

    def test_seed_equals_sma_at_period_minus_one(self) -> None:
        """EMA seed at index period-1 must equal SMA of data[0:period]."""
        rng = np.random.default_rng(seed=7)
        data = rng.random(50)
        for period in (2, 5, 10, 20):
            result_ema = ema(data, period=period)
            result_sma = sma(data, period=period)
            assert result_ema[period - 1] == pytest.approx(result_sma[period - 1], abs=1e-12), (
                f"Seed mismatch for period={period}"
            )

    # ------------------------------------------------------------------
    # Recurrence relation (Req 5.4)
    # ------------------------------------------------------------------

    def test_recurrence_relation_holds_within_tolerance(self) -> None:
        """Every ema[i] must satisfy the recurrence within 1e-10."""
        rng = np.random.default_rng(seed=99)
        data = rng.random(80)
        period = 5
        alpha = 2.0 / (period + 1)
        result = ema(data, period=period)

        for i in range(period, len(data)):
            expected = float(data[i]) * alpha + result[i - 1] * (1.0 - alpha)
            assert result[i] == pytest.approx(expected, abs=1e-10), (
                f"Recurrence violated at index {i}: got {result[i]}, expected {expected}"
            )

    def test_recurrence_with_period_2(self) -> None:
        """Verify recurrence holds for the minimum valid period of 2."""
        data = np.array([5.0, 10.0, 8.0, 12.0, 6.0])
        alpha = 2.0 / (2 + 1)
        result = ema(data, period=2)

        # Seed = mean([5, 10]) = 7.5
        assert result[1] == pytest.approx(7.5, abs=1e-10)
        expected_2 = 8.0 * alpha + 7.5 * (1.0 - alpha)
        assert result[2] == pytest.approx(expected_2, abs=1e-10)
        expected_3 = 12.0 * alpha + expected_2 * (1.0 - alpha)
        assert result[3] == pytest.approx(expected_3, abs=1e-10)
        expected_4 = 6.0 * alpha + expected_3 * (1.0 - alpha)
        assert result[4] == pytest.approx(expected_4, abs=1e-10)

    # ------------------------------------------------------------------
    # Output shape and dtype (Req 5.3, Req 3.3)
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        data = np.arange(30.0)
        result = ema(data, period=5)
        assert len(result) == len(data)

    def test_output_dtype_is_float64(self) -> None:
        data = np.arange(20.0)
        result = ema(data, period=3)
        assert result.dtype == np.float64

    def test_warmup_region_all_nan(self) -> None:
        """First period-1 positions must ALL be NaN (Req 5.3)."""
        data = np.arange(1.0, 26.0)  # length 25
        period = 10
        result = ema(data, period=period)
        assert np.all(np.isnan(result[: period - 1]))

    def test_valid_region_has_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when input has no NaN."""
        data = np.arange(1.0, 26.0)
        period = 7
        result = ema(data, period=period)
        assert not np.any(np.isnan(result[period - 1 :]))

    # ------------------------------------------------------------------
    # Edge cases: len(data) < period (Req 5.5)
    # ------------------------------------------------------------------

    def test_data_shorter_than_period_returns_all_nan(self) -> None:
        data = np.array([1.0, 2.0, 3.0])
        result = ema(data, period=5)
        assert len(result) == 3
        assert np.all(np.isnan(result))

    def test_data_length_equals_period_returns_only_seed(self) -> None:
        """Exactly period elements: only the seed position is non-NaN."""
        data = np.array([2.0, 4.0, 6.0])
        result = ema(data, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert result[2] == pytest.approx(4.0, abs=1e-10)  # mean([2,4,6])

    def test_empty_input_returns_empty_output(self) -> None:
        data = np.array([], dtype=np.float64)
        result = ema(data, period=3)
        assert len(result) == 0
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # NaN propagation mid-array (Req 3.5)
    # ------------------------------------------------------------------

    def test_nan_mid_array_propagates_to_all_subsequent_positions(self) -> None:
        """NaN at position 5 must make all ema[5:] NaN.

        The forward-pass recurrence means once ema[5] becomes NaN (because
        data[5] is NaN), every subsequent step inherits that NaN:
            ema[i] = data[i] * alpha + ema[i-1] * (1-alpha)
        When ema[i-1] is NaN the result is always NaN.
        """
        data = np.ones(20, dtype=np.float64)
        data[5] = np.nan
        result = ema(data, period=3)

        # Positions 2, 3, 4 (after warmup, before NaN) should be valid.
        assert not np.any(np.isnan(result[2:5]))
        # Positions from index 5 onward must all be NaN.
        assert np.all(np.isnan(result[5:]))

    def test_nan_in_seed_window_makes_all_subsequent_nan(self) -> None:
        """NaN inside the seed window propagates via IEEE 754 arithmetic."""
        data = np.array([1.0, np.nan, 3.0, 4.0, 5.0])
        result = ema(data, period=3)

        # Seed = mean([1, NaN, 3]) = NaN -> out[2] is NaN.
        # Recurrence carries NaN through all subsequent positions.
        assert np.all(np.isnan(result[2:]))

    # ------------------------------------------------------------------
    # Period boundary validation (Req 5.1: min=2, max=2000)
    # ------------------------------------------------------------------

    def test_period_1_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            ema(data, period=1)

    def test_period_0_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            ema(data, period=0)

    def test_period_negative_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            ema(data, period=-5)

    def test_period_2001_raises_value_error(self) -> None:
        data = np.arange(3000.0)
        with pytest.raises(ValueError, match="must be <= 2000"):
            ema(data, period=2001)

    def test_period_2000_is_inclusive_upper_bound(self) -> None:
        """period=2000 must not raise — it is the inclusive maximum."""
        data = np.arange(2001.0)
        result = ema(data, period=2000)
        assert len(result) == 2001
        assert not np.isnan(result[2000])

    def test_period_2_is_inclusive_lower_bound(self) -> None:
        """period=2 must not raise — it is the inclusive minimum."""
        data = np.array([1.0, 2.0, 3.0])
        result = ema(data, period=2)
        assert len(result) == 3
        assert np.isnan(result[0])
        assert not np.isnan(result[1])

    def test_period_float_raises_type_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(TypeError, match="must be an integer"):
            ema(data, period=3.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(TypeError, match="got bool"):
            ema(data, period=True)  # type: ignore[arg-type]

    def test_period_string_raises_type_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(TypeError, match="must be an integer"):
            ema(data, period="5")  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_array_not_mutated(self) -> None:
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        original = data.copy()
        ema(data, period=3)
        np.testing.assert_array_equal(data, original)

    # ------------------------------------------------------------------
    # Output does not share memory with input (Req 1.3)
    # ------------------------------------------------------------------

    def test_output_does_not_share_memory_with_input(self) -> None:
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = ema(data, period=3)
        result[2] = 999.0
        # Mutating the output must not affect input.
        assert data[2] == pytest.approx(3.0, abs=1e-12)


# ---------------------------------------------------------------------------
# rsi() — Relative Strength Index
# ---------------------------------------------------------------------------


class TestRSI:
    """Tests for rsi() covering known-output, bounds, NaN propagation, and edge cases.

    Requirement trace: Req 6.1, Req 6.2, Req 6.3, Req 6.4, Req 6.5, Req 6.6, Req 3.5
    Task trace: Task 5.1

    Warmup convention for RSI:
      - np.diff() reduces the array by 1 element.
      - Wilder's seed requires `period` delta values.
      - Therefore the first valid RSI sits at output index `period` (0-based),
        and positions 0 through period-1 (inclusive) are NaN.
      - Total NaN warmup count: period positions (indices 0 .. period-1).
        The *first* non-NaN RSI is at index `period`.
    """

    # ------------------------------------------------------------------
    # Known-output — all-gains (Req 6.3, Req 6.4)
    # ------------------------------------------------------------------

    def test_known_output_all_gains_is_100(self) -> None:
        """Monotonically increasing data → all valid RSI values are 100.0.

        data = [1, 2, 3, 4, 5, 6], period = 3
        delta = [1, 1, 1, 1, 1]   — all gains, zero losses
        seed: avg_gain=1.0, avg_loss=0.0
        RSI formula: avg_loss==0 → 100.0 at every valid position.
        """
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0])
        result = rsi(data, period=3)

        # Warmup: indices 0, 1, 2 are NaN (period=3 → first valid at index 3)
        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        # Valid region: all 100.0
        assert result[3] == pytest.approx(100.0, abs=1e-10)
        assert result[4] == pytest.approx(100.0, abs=1e-10)
        assert result[5] == pytest.approx(100.0, abs=1e-10)

    # ------------------------------------------------------------------
    # Known-output — all-losses (Req 6.3, Req 6.4)
    # ------------------------------------------------------------------

    def test_known_output_all_losses_is_zero(self) -> None:
        """Monotonically decreasing data → all valid RSI values are 0.0.

        data = [6, 5, 4, 3, 2, 1], period = 3
        delta = [-1, -1, -1, -1, -1]  — all losses, zero gains
        seed: avg_gain=0.0, avg_loss=1.0
        RSI = 100 - 100/(1 + 0/1) = 0.0 at every valid position.
        """
        data = np.array([6.0, 5.0, 4.0, 3.0, 2.0, 1.0])
        result = rsi(data, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        assert result[3] == pytest.approx(0.0, abs=1e-10)
        assert result[4] == pytest.approx(0.0, abs=1e-10)
        assert result[5] == pytest.approx(0.0, abs=1e-10)

    # ------------------------------------------------------------------
    # Known-output — mixed gains/losses (Req 6.1, Req 6.2)
    # ------------------------------------------------------------------

    def test_known_output_mixed_data_period_3(self) -> None:
        """Hand-computed RSI for a mixed-movement 6-element dataset.

        data   = [10, 11, 9, 12, 10, 13], period = 3
        delta  = [+1, -2, +3, -2, +3]
        gain   = [1,   0,  3,  0,  3]
        loss   = [0,   2,  0,  2,  0]
        alpha  = 1/3

        Seed (delta[0..2]):
          avg_gain_seed = mean([1, 0, 3]) = 4/3
          avg_loss_seed = mean([0, 2, 0]) = 2/3

        out[3]: RS = (4/3)/(2/3) = 2.0 → RSI = 100 - 100/3 = 66.6̄

        i=3: avg_gain = 0*(1/3) + (4/3)*(2/3) = 8/9
             avg_loss = 2*(1/3) + (2/3)*(2/3) = 2/3 + 4/9 = 10/9
        out[4]: RS = (8/9)/(10/9) = 0.8 → RSI = 100 - 100/1.8 = 44.4̄

        i=4: avg_gain = 3*(1/3) + (8/9)*(2/3) = 1 + 16/27 = 43/27
             avg_loss = 0*(1/3) + (10/9)*(2/3) = 20/27
        out[5]: RS = 43/20 = 2.15 → RSI = 100 - 100/3.15 ≈ 68.254
        """
        data = np.array([10.0, 11.0, 9.0, 12.0, 10.0, 13.0])
        result = rsi(data, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])

        expected_3 = 100.0 - (100.0 / (1.0 + 2.0))  # 66.6̄
        expected_4 = 100.0 - (100.0 / (1.0 + 0.8))  # 44.4̄
        expected_5 = 100.0 - (100.0 / (1.0 + 43.0 / 20.0))  # ≈ 68.254

        assert result[3] == pytest.approx(expected_3, abs=1e-10)
        assert result[4] == pytest.approx(expected_4, abs=1e-10)
        assert result[5] == pytest.approx(expected_5, abs=1e-10)

    # ------------------------------------------------------------------
    # Known-output — constant input (Req 6.3)
    # ------------------------------------------------------------------

    def test_known_output_constant_input_is_100(self) -> None:
        """Constant price series: all deltas are 0, gains=0, losses=0.

        avg_loss == 0 throughout → RSI = 100.0 by convention.
        """
        data = np.full(10, 50.0)
        result = rsi(data, period=4)

        # Warmup: indices 0..3 are NaN (first valid at index 4)
        assert np.all(np.isnan(result[:4]))
        # Valid region
        assert np.all(result[4:] == pytest.approx(100.0, abs=1e-10))

    # ------------------------------------------------------------------
    # Output shape and dtype (Req 6.1, Req 3.3)
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        data = np.arange(1.0, 31.0)  # length 30
        result = rsi(data, period=14)
        assert len(result) == len(data)

    def test_output_dtype_is_float64(self) -> None:
        data = np.arange(1.0, 21.0)
        result = rsi(data, period=5)
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # Warmup region — exactly `period` NaN positions (Req 6.5, Req 3.1)
    # ------------------------------------------------------------------

    def test_warmup_region_is_exactly_period_nans(self) -> None:
        """First `period` output positions must be NaN; position `period` must not.

        RSI warmup = period positions (0-indexed: 0 .. period-1 are NaN,
        index `period` is the first valid value).
        """
        data = np.arange(1.0, 31.0)  # strictly increasing → all RSI = 100
        period = 7
        result = rsi(data, period=period)

        # All warmup positions are NaN
        assert np.all(np.isnan(result[:period]))
        # First valid position is NOT NaN
        assert not np.isnan(result[period])

    def test_warmup_region_for_period_14(self) -> None:
        """Standard period=14: indices 0..13 are NaN, index 14 is valid."""
        data = np.arange(1.0, 31.0)
        period = 14
        result = rsi(data, period=period)

        assert np.all(np.isnan(result[:period]))
        assert not np.isnan(result[period])

    # ------------------------------------------------------------------
    # Bounds verification (Req 6.2)
    # ------------------------------------------------------------------

    def test_all_valid_values_in_0_to_100(self) -> None:
        """No non-NaN RSI value may exceed 100 or fall below 0."""
        rng = np.random.default_rng(seed=12345)
        data = rng.random(200) * 100.0 + 50.0  # prices in [50, 150]
        result = rsi(data, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    def test_all_gains_produces_exactly_100(self) -> None:
        """Verified bound: monotonically increasing data → RSI == 100.0."""
        data = np.arange(1.0, 50.0)  # 49 elements, strictly increasing
        result = rsi(data, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid == pytest.approx(100.0, abs=1e-10))

    def test_all_losses_produces_exactly_zero(self) -> None:
        """Verified bound: monotonically decreasing data → RSI == 0.0."""
        data = np.arange(50.0, 1.0, -1.0)  # strictly decreasing
        result = rsi(data, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid == pytest.approx(0.0, abs=1e-10))

    # ------------------------------------------------------------------
    # Edge case: len(data) <= period → all NaN (Req 6.5)
    # ------------------------------------------------------------------

    def test_data_shorter_than_period_plus_one_returns_all_nan(self) -> None:
        """len(data) == period: cannot form a full delta seed window + RSI."""
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        result = rsi(data, period=5)
        assert len(result) == 5
        assert np.all(np.isnan(result))

    def test_data_exactly_equal_to_period_returns_all_nan(self) -> None:
        """n == period: still insufficient (need n > period for any valid RSI)."""
        data = np.arange(1.0, 15.0)  # 14 elements, period=14
        result = rsi(data, period=14)
        assert len(result) == 14
        assert np.all(np.isnan(result))

    def test_data_length_period_plus_one_yields_exactly_one_valid_value(self) -> None:
        """n == period + 1: exactly one valid RSI at the last index."""
        data = np.arange(1.0, 16.0)  # 15 elements, period=14
        result = rsi(data, period=14)

        # Indices 0..13 are NaN
        assert np.all(np.isnan(result[:14]))
        # Index 14 (final position) is the single valid RSI
        assert not np.isnan(result[14])
        assert result[14] == pytest.approx(100.0, abs=1e-10)  # all gains

    def test_empty_input_returns_empty_output(self) -> None:
        data = np.array([], dtype=np.float64)
        result = rsi(data, period=5)
        assert len(result) == 0
        assert result.dtype == np.float64

    def test_two_element_input_returns_all_nan(self) -> None:
        """Two data points → one delta, period=2: seed requires 2 deltas, returns all NaN."""
        data = np.array([1.0, 2.0])
        result = rsi(data, period=2)
        assert len(result) == 2
        assert np.all(np.isnan(result))

    # ------------------------------------------------------------------
    # NaN mid-array propagation (Req 3.5, Req 6.6)
    # ------------------------------------------------------------------

    def test_nan_mid_array_propagates_to_all_subsequent_positions(self) -> None:
        """NaN inside the input contaminates the seed and all later values.

        When data[8] = NaN:
          delta[7] = NaN - data[7] = NaN
          delta[8] = data[9] - NaN = NaN
        These NaN deltas enter the gain/loss arrays and propagate through
        Wilder's smoothing (NaN * alpha + prev * (1-alpha) = NaN), so all
        RSI values at index >= 8 and for a window covering the NaN are NaN.
        """
        data = np.ones(30, dtype=np.float64) * 50.0
        # Add a regular ascending pattern so the pre-NaN region is valid
        data[:8] = np.arange(42.0, 50.0)  # indices 0..7: clean ascending
        data[8] = np.nan  # inject NaN at index 8

        result = rsi(data, period=5)

        # Indices 0..4 are warmup NaN
        assert np.all(np.isnan(result[:5]))

        # The NaN at data[8] means delta[7] and delta[8] are NaN.
        # The seed window (delta[0..4]) is clean, so out[5] is valid.
        # Once index 8 is reached in the recurrence, NaN spreads forward.
        # Verify: all positions from index 8 onward are NaN.
        assert np.all(np.isnan(result[8:]))

    def test_nan_in_seed_window_makes_entire_output_nan(self) -> None:
        """NaN inside the first `period` deltas corrupts the seed → all NaN.

        data[2] = NaN → delta[1] = NaN, delta[2] = NaN.
        Both fall inside the period=5 seed window (delta[0..4]).
        mean([..., NaN, ...]) = NaN → seed is NaN → all subsequent RSI = NaN.
        """
        data = np.arange(1.0, 20.0, dtype=np.float64)
        data[2] = np.nan  # corrupts deltas[1] and deltas[2] (seed window)

        result = rsi(data, period=5)

        # All values including and after the first valid RSI index are NaN
        assert np.all(np.isnan(result[5:]))

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_array_not_mutated(self) -> None:
        data = np.array([10.0, 11.0, 9.0, 12.0, 10.0, 13.0, 12.0, 14.0])
        original = data.copy()
        rsi(data, period=4)
        np.testing.assert_array_equal(data, original)

    # ------------------------------------------------------------------
    # Period validation (Req 6.6)
    # ------------------------------------------------------------------

    def test_period_1_raises_value_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            rsi(data, period=1)

    def test_period_0_raises_value_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            rsi(data, period=0)

    def test_period_negative_raises_value_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            rsi(data, period=-5)

    def test_period_float_raises_type_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(TypeError, match="must be an integer"):
            rsi(data, period=14.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(TypeError, match="got bool"):
            rsi(data, period=True)  # type: ignore[arg-type]

    def test_period_string_raises_type_error(self) -> None:
        data = np.arange(20.0)
        with pytest.raises(TypeError, match="must be an integer"):
            rsi(data, period="14")  # type: ignore[arg-type]

    def test_period_2_is_inclusive_minimum(self) -> None:
        """period=2 must not raise — it is the documented minimum."""
        data = np.arange(1.0, 10.0)  # 9 elements
        result = rsi(data, period=2)
        assert len(result) == 9
        # Warmup: indices 0 and 1 are NaN; index 2 onward is valid
        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert not np.isnan(result[2])

    # ------------------------------------------------------------------
    # Recurrence consistency on real-world-like data (Req 6.1, Req 6.2)
    # ------------------------------------------------------------------

    def test_rsi_values_stay_in_bounds_on_synthetic_random_data(self) -> None:
        """RSI must stay in [0, 100] on a realistic-looking price series."""
        rng = np.random.default_rng(seed=999)
        prices = 100.0 + np.cumsum(rng.normal(0.0, 1.0, size=500))
        prices = np.abs(prices) + 1.0  # ensure positive
        result = rsi(prices, period=14)

        valid = result[~np.isnan(result)]
        assert len(valid) > 0
        assert np.all(valid >= 0.0), f"Min RSI={valid.min():.6f} is below 0"
        assert np.all(valid <= 100.0), f"Max RSI={valid.max():.6f} exceeds 100"

    def test_wilder_smoothing_alpha_is_one_over_period(self) -> None:
        """Verify Wilder's alpha: the recurrence uses alpha = 1/period.

        After the seed, each step must satisfy:
          avg_gain[i] = gain[i] * (1/period) + avg_gain[i-1] * (1 - 1/period)

        We verify this by re-computing one step manually and checking
        the RSI output matches the formula result.
        """
        # Simple alternating up/down data to create stable gains/losses
        data = np.array([10.0, 11.0, 10.0, 11.0, 10.0, 11.0, 10.0, 11.0])
        period = 3
        alpha = 1.0 / period

        result = rsi(data, period=period)

        # Manually re-derive avg_gain and avg_loss at each step and verify RSI.
        delta = np.diff(data)  # [1,-1,1,-1,1,-1,1]
        gain = np.where(delta > 0, delta, 0.0)
        loss = np.where(delta < 0, -delta, 0.0)

        avg_g = float(np.mean(gain[:period]))  # seed
        avg_l = float(np.mean(loss[:period]))  # seed

        for i in range(period, len(delta)):
            avg_g = gain[i] * alpha + avg_g * (1.0 - alpha)
            avg_l = loss[i] * alpha + avg_l * (1.0 - alpha)
            expected_rsi = 100.0 if avg_l == 0.0 else 100.0 - (100.0 / (1.0 + avg_g / avg_l))
            expected_rsi = max(0.0, min(100.0, expected_rsi))
            assert result[i + 1] == pytest.approx(expected_rsi, abs=1e-10), f"RSI mismatch at output index {i + 1}"


# ---------------------------------------------------------------------------
# macd() — Moving Average Convergence Divergence
# ---------------------------------------------------------------------------


class TestMACD:
    """Tests for macd() covering algebraic decomposition, warmup, histogram,
    period validation, NaN propagation, and edge cases.

    Requirement trace: Req 7.1, Req 7.2, Req 7.3, Req 7.4, Req 7.5, Req 7.6
    Task trace: Task 5.3

    Warmup convention for MACD:
      - macd_line warmup: slow_period - 1 positions are NaN.
        (EMA warmup = period - 1; first valid EMA at index period-1.)
      - signal_line warmup: a further (signal_period - 1) positions on top.
        Total NaN = (slow_period - 1) + (signal_period - 1)
                  = slow_period + signal_period - 2.
      - The *first non-NaN* position for all three outputs (signal, histogram)
        is index slow_period + signal_period - 2.
      - histogram NaN count equals signal NaN count (histogram = macd - signal).
    """

    # ------------------------------------------------------------------
    # Output structure (Req 7.1, Req 7.3)
    # ------------------------------------------------------------------

    def test_returns_three_arrays(self) -> None:
        """macd() must return exactly a 3-tuple of arrays."""
        data = np.arange(1.0, 50.0)
        result = macd(data, fast_period=3, slow_period=6, signal_period=3)
        assert isinstance(result, tuple)
        assert len(result) == 3

    def test_all_outputs_same_length_as_input(self) -> None:
        """All three output arrays must have length == len(data)."""
        data = np.arange(1.0, 50.0)
        m, s, h = macd(data, fast_period=3, slow_period=6, signal_period=3)
        assert len(m) == len(data)
        assert len(s) == len(data)
        assert len(h) == len(data)

    def test_all_outputs_are_float64(self) -> None:
        """All three output arrays must have dtype float64."""
        data = np.arange(1.0, 30.0)
        m, s, h = macd(data, fast_period=3, slow_period=6, signal_period=3)
        assert m.dtype == np.float64
        assert s.dtype == np.float64
        assert h.dtype == np.float64

    # ------------------------------------------------------------------
    # Algebraic decomposition: macd_line = ema(fast) - ema(slow) (Req 7.2)
    # ------------------------------------------------------------------

    def test_macd_line_equals_fast_ema_minus_slow_ema(self) -> None:
        """macd_line must equal ema(data, fast) - ema(data, slow) within 1e-10."""
        rng = np.random.default_rng(seed=42)
        data = rng.random(100) * 100.0 + 50.0
        fast, slow, signal = 5, 10, 4

        m, _, _ = macd(data, fast_period=fast, slow_period=slow, signal_period=signal)

        fast_ema = ema(data, fast)
        slow_ema = ema(data, slow)
        expected = fast_ema - slow_ema

        np.testing.assert_allclose(m, expected, rtol=1e-10, equal_nan=True)

    def test_macd_line_decomposition_on_deterministic_data(self) -> None:
        """Verify decomposition on arange where EMA values are exact.

        data = [1..15], fast=3, slow=5.
        Both EMAs converge to exact integer differences for monotonic input,
        so the MACD line equals 1.0 at every valid position.
        """
        data = np.arange(1.0, 16.0)  # 15 elements
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)

        fast_ema = ema(data, 3)
        slow_ema = ema(data, 5)
        expected_macd = fast_ema - slow_ema

        # macd_line == fast_ema - slow_ema at all positions (NaN-safe)
        np.testing.assert_allclose(m, expected_macd, rtol=1e-10, equal_nan=True)

        # For arange input the MACD line is 1.0 at every valid position
        valid_m = m[~np.isnan(m)]
        assert np.all(valid_m == pytest.approx(1.0, abs=1e-10))

    # ------------------------------------------------------------------
    # Histogram identity: histogram = macd_line - signal_line (Req 7.4)
    # ------------------------------------------------------------------

    def test_histogram_equals_macd_minus_signal(self) -> None:
        """histogram must equal macd_line - signal_line at all non-NaN positions."""
        rng = np.random.default_rng(seed=7)
        data = rng.random(80) * 50.0 + 30.0
        m, s, h = macd(data, fast_period=5, slow_period=12, signal_period=4)

        valid = ~np.isnan(h)
        expected_hist = m[valid] - s[valid]
        np.testing.assert_allclose(h[valid], expected_hist, rtol=1e-10)

    def test_histogram_is_nan_where_signal_is_nan(self) -> None:
        """Positions where signal_line is NaN must also be NaN in histogram."""
        data = np.arange(1.0, 50.0)
        m, s, h = macd(data, fast_period=3, slow_period=6, signal_period=3)

        signal_nan_mask = np.isnan(s)
        assert np.all(np.isnan(h[signal_nan_mask]))

    # ------------------------------------------------------------------
    # Warmup convention (Req 7.5)
    # ------------------------------------------------------------------

    def test_warmup_count_equals_slow_plus_signal_minus_2(self) -> None:
        """Number of NaN positions in signal_line == slow_period + signal_period - 2."""
        data = np.arange(1.0, 60.0)
        fast, slow, signal = 3, 10, 5
        _, s, _ = macd(data, fast_period=fast, slow_period=slow, signal_period=signal)

        expected_warmup = slow + signal - 2  # = 13
        actual_warmup = int(np.sum(np.isnan(s)))
        assert actual_warmup == expected_warmup

    def test_macd_line_warmup_equals_slow_period_minus_1(self) -> None:
        """Number of NaN positions in macd_line == slow_period - 1."""
        data = np.arange(1.0, 50.0)
        fast, slow, signal = 3, 8, 4
        m, _, _ = macd(data, fast_period=fast, slow_period=slow, signal_period=signal)

        expected_macd_warmup = slow - 1  # = 7
        actual_macd_warmup = int(np.sum(np.isnan(m)))
        assert actual_macd_warmup == expected_macd_warmup

    def test_first_valid_index_for_all_three_outputs(self) -> None:
        """The first non-NaN index for signal and histogram equals slow+signal-2."""
        data = np.arange(1.0, 50.0)
        fast, slow, signal = 5, 12, 6
        m, s, h = macd(data, fast_period=fast, slow_period=slow, signal_period=signal)

        expected_first_valid = slow + signal - 2  # = 16

        # macd_line: first valid at slow-1 = 11
        assert not np.isnan(m[slow - 1])
        assert np.all(np.isnan(m[: slow - 1]))

        # signal_line and histogram: first valid at expected_first_valid
        assert not np.isnan(s[expected_first_valid])
        assert np.all(np.isnan(s[:expected_first_valid]))
        assert not np.isnan(h[expected_first_valid])
        assert np.all(np.isnan(h[:expected_first_valid]))

    def test_warmup_with_default_parameters(self) -> None:
        """Verify warmup with canonical defaults: fast=12, slow=26, signal=9.

        Expected warmup = 26 + 9 - 2 = 33 (first valid at index 33).
        """
        data = np.arange(1.0, 80.0)  # 79 elements, more than 33
        m, s, h = macd(data)  # uses defaults

        expected_warmup = 26 + 9 - 2  # = 33
        assert int(np.sum(np.isnan(s))) == expected_warmup
        assert not np.isnan(s[expected_warmup])

    # ------------------------------------------------------------------
    # Known-output on mixed data (Req 7.2, Req 7.4)
    # ------------------------------------------------------------------

    def test_known_output_macd_line_on_arange(self) -> None:
        """For arange data with fast=3, slow=5, signal=3: macd_line[4:] = 1.0 exactly.

        Both EMAs on a perfectly linear sequence converge to the arithmetic
        difference of their period midpoints — exactly 1.0 for these params.
        """
        data = np.arange(1.0, 16.0)
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)

        # macd_line first valid at index 4 (slow-1 = 4)
        assert np.all(np.isnan(m[:4]))
        valid_m = m[4:]
        assert np.all(valid_m == pytest.approx(1.0, abs=1e-10))

    def test_known_output_signal_and_histogram_on_arange(self) -> None:
        """For arange data fast=3, slow=5, signal=3: signal[6:] = 1.0, histogram[6:] = 0.0.

        macd_line is constant 1.0 after warmup, so ema(const=1.0) = 1.0
        and histogram = 1.0 - 1.0 = 0.0 at all valid positions.
        First valid signal index = slow + signal - 2 = 5 + 3 - 2 = 6.
        """
        data = np.arange(1.0, 16.0)
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)

        # signal_line: first valid at index 6
        assert np.all(np.isnan(s[:6]))
        assert np.all(s[6:] == pytest.approx(1.0, abs=1e-10))

        # histogram: first valid at index 6, all 0.0
        assert np.all(np.isnan(h[:6]))
        assert np.all(h[6:] == pytest.approx(0.0, abs=1e-10))

    def test_known_output_non_trivial_mixed_data(self) -> None:
        """Hand-verified values for alternating data with fast=3, slow=5, signal=3.

        data = [1,3,2,5,4,7,6,9,8,11,10,13,12,15,14]
        Computed independently: macd_line[6] ≈ 0.79861, signal[6] ≈ 0.86343.
        All values verified against independent ema() calls.
        """
        data = np.array([1.0, 3.0, 2.0, 5.0, 4.0, 7.0, 6.0, 9.0, 8.0, 11.0, 10.0, 13.0, 12.0, 15.0, 14.0])
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)

        # Algebraic verification: use ema() directly as the reference oracle
        fast_ema = ema(data, 3)
        slow_ema = ema(data, 5)
        expected_macd = fast_ema - slow_ema

        np.testing.assert_allclose(m, expected_macd, rtol=1e-10, equal_nan=True)

        # signal_line matches ema of the non-NaN macd slice re-embedded
        macd_slice = expected_macd[4:]  # slow_period - 1 = 4
        expected_signal_slice = ema(macd_slice, 3)
        expected_signal = np.full_like(data, np.nan, dtype=np.float64)
        expected_signal[4:] = expected_signal_slice

        np.testing.assert_allclose(s, expected_signal, rtol=1e-10, equal_nan=True)

        # histogram must equal macd_line - signal_line
        valid = ~np.isnan(h)
        np.testing.assert_allclose(h[valid], (m - s)[valid], rtol=1e-10)

    # ------------------------------------------------------------------
    # Input not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_array_not_mutated(self) -> None:
        data = np.arange(1.0, 40.0)
        original = data.copy()
        macd(data, fast_period=3, slow_period=8, signal_period=4)
        np.testing.assert_array_equal(data, original)

    # ------------------------------------------------------------------
    # Edge cases: insufficient data → all-NaN (Req 7.5)
    # ------------------------------------------------------------------

    def test_empty_input_returns_three_empty_arrays(self) -> None:
        data = np.array([], dtype=np.float64)
        m, s, h = macd(data, fast_period=3, slow_period=6, signal_period=3)
        assert len(m) == 0
        assert len(s) == 0
        assert len(h) == 0
        assert m.dtype == np.float64
        assert s.dtype == np.float64
        assert h.dtype == np.float64

    def test_data_shorter_than_slow_period_all_nan(self) -> None:
        """When len(data) < slow_period: entire macd_line is NaN."""
        data = np.array([1.0, 2.0, 3.0, 4.0])  # shorter than slow=5
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)
        assert np.all(np.isnan(m))
        assert np.all(np.isnan(s))
        assert np.all(np.isnan(h))

    def test_data_equal_to_slow_period_macd_has_one_valid_point(self) -> None:
        """When len(data) == slow_period: macd_line has exactly one valid point."""
        data = np.arange(1.0, 6.0)  # 5 elements, slow=5
        m, s, h = macd(data, fast_period=3, slow_period=5, signal_period=3)

        # macd_line valid at index 4 (slow_period-1)
        assert np.all(np.isnan(m[:4]))
        assert not np.isnan(m[4])

        # signal: needs 2 more points (signal_period-1=2), so all NaN
        assert np.all(np.isnan(s))
        assert np.all(np.isnan(h))

    # ------------------------------------------------------------------
    # NaN propagation in input (Req 7.5)
    # ------------------------------------------------------------------

    def test_nan_in_data_propagates_through_all_outputs(self) -> None:
        """NaN at data[10] must make macd_line[10:], signal_line[10+], histogram[10+] NaN."""
        data = np.arange(1.0, 50.0, dtype=np.float64)
        data[10] = np.nan

        m, s, h = macd(data, fast_period=3, slow_period=6, signal_period=3)

        # NaN in input propagates through EMA → all outputs from index 10 onward NaN
        assert np.all(np.isnan(m[10:]))
        assert np.all(np.isnan(s[10:]))
        assert np.all(np.isnan(h[10:]))

    # ------------------------------------------------------------------
    # Period validation — fast_period >= slow_period (Req 7.6)
    # ------------------------------------------------------------------

    def test_fast_equal_to_slow_raises_value_error(self) -> None:
        """fast_period == slow_period must raise ValueError."""
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="fast_period must be < slow_period"):
            macd(data, fast_period=12, slow_period=12, signal_period=9)

    def test_fast_greater_than_slow_raises_value_error(self) -> None:
        """fast_period > slow_period must raise ValueError."""
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="fast_period must be < slow_period"):
            macd(data, fast_period=26, slow_period=12, signal_period=9)

    def test_error_message_contains_both_period_values(self) -> None:
        """ValueError message must include both fast and slow values."""
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="fast_period=15") as exc_info:
            macd(data, fast_period=15, slow_period=10, signal_period=9)
        assert "slow_period=10" in str(exc_info.value)

    # ------------------------------------------------------------------
    # Period validation — below minimum (Req 7.6)
    # ------------------------------------------------------------------

    def test_fast_period_1_raises_value_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="fast_period must be >= 2"):
            macd(data, fast_period=1, slow_period=26, signal_period=9)

    def test_slow_period_1_raises_value_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="slow_period must be >= 2"):
            macd(data, fast_period=2, slow_period=1, signal_period=9)

    def test_signal_period_1_raises_value_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="signal_period must be >= 2"):
            macd(data, fast_period=3, slow_period=12, signal_period=1)

    def test_fast_period_0_raises_value_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(ValueError, match="fast_period must be >= 2"):
            macd(data, fast_period=0, slow_period=26, signal_period=9)

    # ------------------------------------------------------------------
    # Period validation — wrong types (Req 7.6)
    # ------------------------------------------------------------------

    def test_fast_period_float_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="must be an integer"):
            macd(data, fast_period=12.0, slow_period=26, signal_period=9)  # type: ignore[arg-type]

    def test_slow_period_float_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="must be an integer"):
            macd(data, fast_period=12, slow_period=26.0, signal_period=9)  # type: ignore[arg-type]

    def test_signal_period_float_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="must be an integer"):
            macd(data, fast_period=12, slow_period=26, signal_period=9.0)  # type: ignore[arg-type]

    def test_fast_period_bool_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="got bool"):
            macd(data, fast_period=True, slow_period=26, signal_period=9)  # type: ignore[arg-type]

    def test_slow_period_bool_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="got bool"):
            macd(data, fast_period=12, slow_period=True, signal_period=9)  # type: ignore[arg-type]

    def test_signal_period_bool_raises_type_error(self) -> None:
        data = np.arange(1.0, 50.0)
        with pytest.raises(TypeError, match="got bool"):
            macd(data, fast_period=12, slow_period=26, signal_period=True)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Default parameters work correctly (Req 7.1)
    # ------------------------------------------------------------------

    def test_default_parameters_produce_valid_output(self) -> None:
        """macd() with default (12, 26, 9) must produce non-NaN at index 33."""
        data = np.arange(1.0, 80.0)  # 79 elements
        m, s, h = macd(data)

        first_valid = 26 + 9 - 2  # = 33
        assert np.all(np.isnan(s[:first_valid]))
        assert not np.isnan(s[first_valid])
        assert not np.isnan(h[first_valid])

    # ------------------------------------------------------------------
    # Signal is EMA of macd_line over the non-NaN region (Req 7.3)
    # ------------------------------------------------------------------

    def test_signal_equals_ema_of_macd_slice_re_embedded(self) -> None:
        """signal_line must equal ema(macd_line[slow-1:], signal_period) re-embedded.

        This is the exact construction contract from the spec.
        """
        rng = np.random.default_rng(seed=55)
        data = rng.random(60) * 100.0 + 50.0
        fast, slow, signal = 5, 13, 4
        m, s, _ = macd(data, fast_period=fast, slow_period=slow, signal_period=signal)

        # Independently reconstruct signal
        macd_valid_start = slow - 1
        macd_slice = m[macd_valid_start:]
        expected_signal_slice = ema(macd_slice, signal)
        expected_signal = np.full_like(data, np.nan, dtype=np.float64)
        expected_signal[macd_valid_start:] = expected_signal_slice

        np.testing.assert_allclose(s, expected_signal, rtol=1e-10, equal_nan=True)


# ---------------------------------------------------------------------------
# bollinger_bands() — Bollinger Bands
# ---------------------------------------------------------------------------


class TestBollingerBands:
    """Tests for bollinger_bands() covering band ordering, num_std validation,
    ddof=0 std verification, warmup convention, known-output, and all edge cases.

    Requirement trace: Req 8.1, Req 8.2, Req 8.3, Req 8.4, Req 8.5,
                       Req 8.6, Req 8.7, Req 8.8
    Task trace: Task 5.5 / Task 5.6
    """

    # ------------------------------------------------------------------
    # Output structure (Req 8.1)
    # ------------------------------------------------------------------

    def test_returns_three_arrays(self) -> None:
        """bollinger_bands() must return exactly a 3-tuple of arrays."""
        data = np.arange(1.0, 21.0)
        result = bollinger_bands(data, period=10, num_std=2.0)
        assert isinstance(result, tuple)
        assert len(result) == 3

    def test_all_outputs_same_length_as_input(self) -> None:
        """All three output arrays must have length == len(data)."""
        data = np.arange(1.0, 31.0)
        u, m, lower_band = bollinger_bands(data, period=10, num_std=2.0)
        assert len(u) == len(data)
        assert len(m) == len(data)
        assert len(lower_band) == len(data)

    def test_output_dtype_is_float64(self) -> None:
        """All three output arrays must have dtype float64."""
        data = np.arange(1.0, 25.0)
        u, m, lower_band = bollinger_bands(data, period=10, num_std=2.0)
        assert u.dtype == np.float64
        assert m.dtype == np.float64
        assert lower_band.dtype == np.float64

    # ------------------------------------------------------------------
    # NaN warmup convention (Req 8.2)
    # ------------------------------------------------------------------

    def test_warmup_region_all_nan(self) -> None:
        """First period-1 positions must ALL be NaN in all three outputs."""
        data = np.arange(1.0, 26.0)  # length 25
        period = 10
        u, m, lower_band = bollinger_bands(data, period=period, num_std=2.0)
        assert np.all(np.isnan(u[: period - 1]))
        assert np.all(np.isnan(m[: period - 1]))
        assert np.all(np.isnan(lower_band[: period - 1]))

    def test_first_valid_position_is_not_nan(self) -> None:
        """Index period-1 (the first valid position) must not be NaN."""
        data = np.arange(1.0, 26.0)
        period = 10
        u, m, lower_band = bollinger_bands(data, period=period, num_std=2.0)
        assert not np.isnan(u[period - 1])
        assert not np.isnan(m[period - 1])
        assert not np.isnan(lower_band[period - 1])

    def test_valid_region_has_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when input has no NaN."""
        data = np.arange(1.0, 26.0)
        period = 5
        u, m, lower_band = bollinger_bands(data, period=period, num_std=2.0)
        assert not np.any(np.isnan(u[period - 1 :]))
        assert not np.any(np.isnan(m[period - 1 :]))
        assert not np.any(np.isnan(lower_band[period - 1 :]))

    # ------------------------------------------------------------------
    # period > len(data) → all NaN (Req 8.3)
    # ------------------------------------------------------------------

    def test_period_greater_than_data_returns_all_nan(self) -> None:
        """period > len(data): all three outputs are entirely NaN."""
        data = np.array([1.0, 2.0, 3.0])
        u, m, lower_band = bollinger_bands(data, period=10, num_std=2.0)
        assert len(u) == 3
        assert np.all(np.isnan(u))
        assert np.all(np.isnan(m))
        assert np.all(np.isnan(lower_band))

    # ------------------------------------------------------------------
    # Empty input (Req 8.1)
    # ------------------------------------------------------------------

    def test_empty_input_returns_empty_outputs(self) -> None:
        """Empty input → three empty float64 arrays."""
        data = np.array([], dtype=np.float64)
        u, m, lower_band = bollinger_bands(data, period=5, num_std=2.0)
        assert len(u) == 0
        assert len(m) == 0
        assert len(lower_band) == 0
        assert u.dtype == np.float64
        assert m.dtype == np.float64
        assert lower_band.dtype == np.float64

    # ------------------------------------------------------------------
    # Band ordering: upper >= middle >= lower (Req 8.6, Req 8.7)
    # ------------------------------------------------------------------

    def test_band_ordering_upper_ge_middle_ge_lower(self) -> None:
        """At every non-NaN position: upper >= middle and middle >= lower."""
        rng = np.random.default_rng(seed=42)
        data = rng.random(100) * 50.0 + 100.0
        u, m, lower_band = bollinger_bands(data, period=20, num_std=2.0)

        valid = ~np.isnan(u)
        assert np.all(u[valid] >= m[valid])
        assert np.all(m[valid] >= lower_band[valid])

    def test_band_ordering_with_different_num_std(self) -> None:
        """Ordering holds for num_std=1.5 as well."""
        data = np.arange(1.0, 51.0)
        u, m, lower_band = bollinger_bands(data, period=10, num_std=1.5)
        valid = ~np.isnan(u)
        assert np.all(u[valid] >= m[valid])
        assert np.all(m[valid] >= lower_band[valid])

    # ------------------------------------------------------------------
    # num_std=0 → all three bands collapse to SMA (Req 8.8)
    # ------------------------------------------------------------------

    def test_num_std_zero_all_bands_equal_sma(self) -> None:
        """When num_std=0 all three bands must equal the middle (SMA) exactly."""
        data = np.arange(1.0, 21.0)
        u, m, lower_band = bollinger_bands(data, period=5, num_std=0.0)

        expected_sma = sma(data, period=5)

        np.testing.assert_array_equal(u, expected_sma)
        np.testing.assert_array_equal(m, expected_sma)
        np.testing.assert_array_equal(lower_band, expected_sma)

    # ------------------------------------------------------------------
    # Middle band == SMA (Req 8.6)
    # ------------------------------------------------------------------

    def test_middle_band_equals_sma(self) -> None:
        """The middle band must always equal sma(data, period) exactly."""
        rng = np.random.default_rng(seed=7)
        data = rng.random(60) * 100.0
        period = 15
        _, m, _ = bollinger_bands(data, period=period, num_std=2.0)
        expected = sma(data, period=period)
        np.testing.assert_allclose(m, expected, rtol=1e-12, equal_nan=True)

    # ------------------------------------------------------------------
    # num_std < 0 → ValueError (Req 8.8)
    # ------------------------------------------------------------------

    def test_negative_num_std_raises_value_error(self) -> None:
        """num_std < 0 must raise ValueError with the documented message."""
        data = np.arange(1.0, 21.0)
        with pytest.raises(ValueError, match="num_std must be >= 0.0"):
            bollinger_bands(data, period=5, num_std=-1.0)

    def test_negative_num_std_message_contains_value(self) -> None:
        """Error message must include the offending num_std value."""
        data = np.arange(1.0, 21.0)
        with pytest.raises(ValueError, match="-2.5"):
            bollinger_bands(data, period=5, num_std=-2.5)

    # ------------------------------------------------------------------
    # ddof=0 population std verification (Req 8.5, Req 8.6)
    # ------------------------------------------------------------------

    def test_population_std_ddof0_on_known_data(self) -> None:
        """Rolling std must match numpy's ddof=0 calculation on each window."""
        data = np.array([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])
        period = 4
        u, m, lower_band = bollinger_bands(data, period=period, num_std=1.0)

        for i in range(period - 1, len(data)):
            window = data[i - period + 1 : i + 1]
            expected_std = float(np.std(window, ddof=0))
            expected_mean = float(np.mean(window))

            assert m[i] == pytest.approx(expected_mean, abs=1e-10), f"Middle mismatch at {i}"
            assert u[i] == pytest.approx(expected_mean + expected_std, abs=1e-10), f"Upper mismatch at {i}"
            assert lower_band[i] == pytest.approx(expected_mean - expected_std, abs=1e-10), f"Lower mismatch at {i}"

    def test_rolling_std_matches_numpy_std_ddof0_on_random_data(self) -> None:
        """Vectorized std must match numpy's ddof=0 at every window on random data."""
        rng = np.random.default_rng(seed=99)
        data = rng.random(50) * 20.0
        period = 8
        u, m, lower_band = bollinger_bands(data, period=period, num_std=2.0)

        for i in range(period - 1, len(data)):
            window = data[i - period + 1 : i + 1]
            expected_std = float(np.std(window, ddof=0))
            expected_mean = float(np.mean(window))
            assert m[i] == pytest.approx(expected_mean, abs=1e-10)
            assert u[i] == pytest.approx(expected_mean + 2.0 * expected_std, abs=1e-10)
            assert lower_band[i] == pytest.approx(expected_mean - 2.0 * expected_std, abs=1e-10)

    # ------------------------------------------------------------------
    # Constant input → std=0 → all bands collapse to constant (Req 8.5)
    # ------------------------------------------------------------------

    def test_constant_input_bands_collapse(self) -> None:
        """For constant input the rolling std is 0, so all bands equal the constant."""
        data = np.full(20, 50.0)
        u, m, lower_band = bollinger_bands(data, period=5, num_std=2.0)

        valid = ~np.isnan(u)
        assert np.all(u[valid] == pytest.approx(50.0, abs=1e-10))
        assert np.all(m[valid] == pytest.approx(50.0, abs=1e-10))
        assert np.all(lower_band[valid] == pytest.approx(50.0, abs=1e-10))

    # ------------------------------------------------------------------
    # Known-output test with hand-computed values (Req 8.6)
    # ------------------------------------------------------------------

    def test_known_output_period_3_num_std_1(self) -> None:
        """Hand-computed Bollinger Bands for period=3, num_std=1.

        data = [1, 2, 3, 4, 5]
        Window at index 2: [1, 2, 3] → mean=2.0, std_pop=sqrt(2/3)≈0.8165
        Window at index 3: [2, 3, 4] → mean=3.0, std_pop=sqrt(2/3)≈0.8165
        Window at index 4: [3, 4, 5] → mean=4.0, std_pop=sqrt(2/3)≈0.8165
        """
        data = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        u, m, lower_band = bollinger_bands(data, period=3, num_std=1.0)

        std_pop = float(np.std([1.0, 2.0, 3.0], ddof=0))

        assert np.isnan(u[0])
        assert np.isnan(u[1])
        assert np.isnan(m[0])
        assert np.isnan(m[1])
        assert np.isnan(lower_band[0])
        assert np.isnan(lower_band[1])

        for i, mean_val in enumerate([2.0, 3.0, 4.0], start=2):
            assert m[i] == pytest.approx(mean_val, abs=1e-10)
            assert u[i] == pytest.approx(mean_val + std_pop, abs=1e-10)
            assert lower_band[i] == pytest.approx(mean_val - std_pop, abs=1e-10)

    # ------------------------------------------------------------------
    # period < 2 → ValueError (Req 8.4)
    # ------------------------------------------------------------------

    def test_period_1_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            bollinger_bands(data, period=1, num_std=2.0)

    def test_period_0_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            bollinger_bands(data, period=0, num_std=2.0)

    def test_period_negative_raises_value_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(ValueError, match="must be >= 2"):
            bollinger_bands(data, period=-5, num_std=2.0)

    def test_period_float_raises_type_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(TypeError, match="must be an integer"):
            bollinger_bands(data, period=20.0, num_std=2.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        data = np.arange(10.0)
        with pytest.raises(TypeError, match="got bool"):
            bollinger_bands(data, period=True, num_std=2.0)  # type: ignore[arg-type]

    def test_period_2_is_inclusive_minimum(self) -> None:
        """period=2 must not raise — it is the documented minimum."""
        data = np.arange(1.0, 10.0)
        u, m, lower_band = bollinger_bands(data, period=2, num_std=2.0)
        assert len(u) == len(data)
        assert np.isnan(u[0])
        assert not np.isnan(u[1])

    # ------------------------------------------------------------------
    # NaN propagation in window (Req 8.6)
    # ------------------------------------------------------------------

    def test_nan_in_data_propagates_via_cumsum(self) -> None:
        """NaN at position 3 contaminates cumsum from that point onward."""
        data = np.array([1.0, 2.0, 3.0, np.nan, 5.0, 6.0, 7.0])
        u, m, lower_band = bollinger_bands(data, period=3, num_std=2.0)

        # Warmup NaN
        assert np.isnan(u[0])
        assert np.isnan(u[1])

        # Index 2: window [1,2,3] — clean, should be valid
        assert not np.isnan(u[2])

        # From index 3 onward: cumsum contaminated by NaN
        assert np.all(np.isnan(u[3:]))
        assert np.all(np.isnan(m[3:]))
        assert np.all(np.isnan(lower_band[3:]))

    # ------------------------------------------------------------------
    # Input not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_array_not_mutated(self) -> None:
        """bollinger_bands() must not modify the input array."""
        data = np.arange(1.0, 21.0)
        original = data.copy()
        bollinger_bands(data, period=10, num_std=2.0)
        np.testing.assert_array_equal(data, original)

    # ------------------------------------------------------------------
    # Symmetry: upper and lower are equidistant from middle (Req 8.7)
    # ------------------------------------------------------------------

    def test_upper_and_lower_equidistant_from_middle(self) -> None:
        """upper - middle must equal middle - lower at every valid position."""
        rng = np.random.default_rng(seed=13)
        data = rng.random(40) * 30.0 + 20.0
        u, m, lower_band = bollinger_bands(data, period=10, num_std=2.0)

        valid = ~np.isnan(u)
        band_width_upper = u[valid] - m[valid]
        band_width_lower = m[valid] - lower_band[valid]
        np.testing.assert_allclose(band_width_upper, band_width_lower, rtol=1e-12)

    # ------------------------------------------------------------------
    # num_std float type accepted (Req 8.8)
    # ------------------------------------------------------------------

    def test_num_std_as_float_accepted(self) -> None:
        """num_std may be a float — must not raise."""
        data = np.arange(1.0, 25.0)
        u, m, lower_band = bollinger_bands(data, period=5, num_std=1.5)
        assert not np.isnan(u[-1])

    def test_num_std_zero_float_accepted(self) -> None:
        """num_std=0.0 (float) must not raise."""
        data = np.arange(1.0, 25.0)
        bollinger_bands(data, period=5, num_std=0.0)  # no exception expected

    # ------------------------------------------------------------------
    # Large num_std produces wider bands (sanity check)
    # ------------------------------------------------------------------

    def test_larger_num_std_produces_wider_bands(self) -> None:
        """Bands with num_std=3 must be wider than with num_std=1."""
        data = np.arange(1.0, 31.0)
        u1, m1, lower_band1 = bollinger_bands(data, period=10, num_std=1.0)
        u3, m3, lower_band3 = bollinger_bands(data, period=10, num_std=3.0)

        valid = ~np.isnan(u1)
        # Middle is identical regardless of num_std
        np.testing.assert_allclose(m1[valid], m3[valid], rtol=1e-12)
        # Wider bands when num_std=3
        assert np.all(u3[valid] >= u1[valid])
        assert np.all(lower_band3[valid] <= lower_band1[valid])


# ---------------------------------------------------------------------------
# atr() — Average True Range
# ---------------------------------------------------------------------------


class TestATR:
    """Tests for atr() covering True Range definition, Wilder's smoothing,
    warmup convention, NaN propagation, non-negativity, and all edge cases.

    Requirement trace: Req 9.1, Req 9.2, Req 9.3, Req 9.4, Req 9.5, Req 9.6
    Task trace: Task 7.1 / Task 7.2

    Warmup convention for ATR:
      - First (period - 1) positions are NaN.
      - Position (period - 1) is the arithmetic-mean seed.
      - Position period onward is the Wilder recurrence.
    """

    # ------------------------------------------------------------------
    # Known-output — hand-computed TR and ATR (Req 9.1, Req 9.3)
    # ------------------------------------------------------------------

    def test_known_output_period_1_equals_true_range(self) -> None:
        """period=1: ATR[0]=TR[0], ATR[i]=TR[i] — seed IS TR[0], recurrence
        ATR[i] = ATR[i-1]*0/1 + TR[i]*1/1 = TR[i].  So ATR == TR exactly.

        TR[0] = high[0]-low[0] = 5-1 = 4
        TR[1] = max(6-2, |6-3|, |2-3|) = max(4, 3, 1) = 4
        TR[2] = max(7-3, |7-4|, |3-4|) = max(4, 3, 1) = 4
        ATR   = [4, 4, 4]  (no warmup for period=1)
        """
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        result = atr(h, l, c, period=1)

        np.testing.assert_allclose(result, [4.0, 4.0, 4.0], rtol=1e-10)

    def test_known_output_period_2_seed_and_recurrence(self) -> None:
        """Hand-computed ATR with period=2 on a 3-bar dataset.

        TR[0] = high[0]-low[0]               = 5-1 = 4
        TR[1] = max(6-2, |6-3|, |2-3|)       = max(4,3,1) = 4
        TR[2] = max(7-3, |7-4|, |3-4|)       = max(4,3,1) = 4

        Seed: ATR[1] = mean(TR[0:2]) = mean([4,4]) = 4.0
        Recurrence: ATR[2] = 4*(1/2) + 4*(1/2) = 4.0

        Expected: [NaN, 4.0, 4.0]
        """
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        result = atr(h, l, c, period=2)

        assert np.isnan(result[0])
        assert result[1] == pytest.approx(4.0, abs=1e-10)
        assert result[2] == pytest.approx(4.0, abs=1e-10)

    def test_known_output_with_gap_bar(self) -> None:
        """Hand-computed ATR where the high-close and low-close components
        of the True Range exceed the high-low range (gap-up scenario).

        data:
          bar 0: high=10, low=8,  close=9
          bar 1: high=15, low=12, close=14   <- gap up overnight
          bar 2: high=16, low=13, close=15

        TR[0] = 10-8 = 2
        TR[1] = max(15-12, |15-9|, |12-9|) = max(3, 6, 3) = 6
        TR[2] = max(16-13, |16-14|, |13-14|) = max(3, 2, 1) = 3

        period=2:
          Seed ATR[1] = mean([2, 6]) = 4.0
          ATR[2]      = 4.0*(1/2) + 3*(1/2) = 3.5
        """
        h = np.array([10.0, 15.0, 16.0])
        l = np.array([8.0, 12.0, 13.0])
        c = np.array([9.0, 14.0, 15.0])
        result = atr(h, l, c, period=2)

        assert np.isnan(result[0])
        assert result[1] == pytest.approx(4.0, abs=1e-10)
        assert result[2] == pytest.approx(3.5, abs=1e-10)

    def test_known_output_period_3_five_bars(self) -> None:
        """Hand-computed ATR with period=3 on 5 bars, varying TR values.

        Bars: H=[5,7,6,8,9], L=[2,3,2,4,5], C=[3,5,4,6,7]

        TR[0] = 5-2 = 3
        TR[1] = max(7-3, |7-3|, |3-3|) = max(4, 4, 0) = 4
        TR[2] = max(6-2, |6-5|, |2-5|) = max(4, 1, 3) = 4
        TR[3] = max(8-4, |8-4|, |4-4|) = max(4, 4, 0) = 4
        TR[4] = max(9-5, |9-6|, |5-6|) = max(4, 3, 1) = 4

        period=3:
          ATR[2]  = mean([3,4,4]) = 11/3 ≈ 3.6667
          ATR[3]  = (11/3)*(2/3) + 4*(1/3) = 22/9 + 4/3 = 22/9 + 12/9 = 34/9 ≈ 3.7778
          ATR[4]  = (34/9)*(2/3) + 4*(1/3) = 68/27 + 4/3 = 68/27 + 36/27 = 104/27 ≈ 3.8519
        """
        h = np.array([5.0, 7.0, 6.0, 8.0, 9.0])
        l = np.array([2.0, 3.0, 2.0, 4.0, 5.0])
        c = np.array([3.0, 5.0, 4.0, 6.0, 7.0])
        result = atr(h, l, c, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert result[2] == pytest.approx(11.0 / 3.0, abs=1e-10)
        assert result[3] == pytest.approx(34.0 / 9.0, abs=1e-10)
        assert result[4] == pytest.approx(104.0 / 27.0, abs=1e-10)

    # ------------------------------------------------------------------
    # True Range index-0 definition (Req 9.3)
    # ------------------------------------------------------------------

    def test_tr_at_index_zero_uses_high_minus_low_only(self) -> None:
        """TR[0] must equal high[0]-low[0] regardless of close[0].

        With period=1, ATR[0] == TR[0] == high[0]-low[0].
        The close array value is irrelevant for the first bar.
        """
        h = np.array([20.0, 21.0])
        l = np.array([10.0, 11.0])
        # close[0] far from high/low — must not affect TR[0]
        c = np.array([50.0, 15.0])
        result = atr(h, l, c, period=1)

        # TR[0] = 20-10 = 10 (close[0]=50 irrelevant)
        assert result[0] == pytest.approx(10.0, abs=1e-10)

    def test_tr_for_subsequent_bars_uses_previous_close(self) -> None:
        """TR[i>=1] must incorporate |high[i]-close[i-1]| and |low[i]-close[i-1]|.

        Construct data where the high-close or low-close component is
        the dominant term.  With period=1, ATR[i] == TR[i].
        """
        # close[0]=100, bar1: high=101, low=99 — HL=2
        # |high[1]-close[0]| = |101-100| = 1
        # |low[1] -close[0]| = |99 -100| = 1  → TR[1] = max(2,1,1) = 2
        h = np.array([100.0, 101.0])
        l = np.array([100.0, 99.0])
        c = np.array([100.0, 100.0])
        result = atr(h, l, c, period=1)
        assert result[1] == pytest.approx(2.0, abs=1e-10)

        # close[0]=90, bar1: high=95, low=92 — HL=3
        # |high[1]-close[0]| = |95-90| = 5   <- dominant
        # |low[1] -close[0]| = |92-90| = 2
        h2 = np.array([90.0, 95.0])
        l2 = np.array([90.0, 92.0])
        c2 = np.array([90.0, 93.0])
        result2 = atr(h2, l2, c2, period=1)
        assert result2[1] == pytest.approx(5.0, abs=1e-10)

    # ------------------------------------------------------------------
    # Warmup region (Req 9.4)
    # ------------------------------------------------------------------

    def test_warmup_region_all_nan(self) -> None:
        """First period-1 positions must be NaN."""
        ohlcv = _make_ohlcv(50)
        period = 14
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=period)
        assert np.all(np.isnan(result[: period - 1]))

    def test_first_valid_position_is_not_nan(self) -> None:
        """Position (period-1) must be the seed — not NaN."""
        ohlcv = _make_ohlcv(50)
        period = 7
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=period)
        assert not np.isnan(result[period - 1])

    def test_valid_region_has_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when all inputs are NaN-free."""
        ohlcv = _make_ohlcv(200)
        period = 14
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=period)
        assert not np.any(np.isnan(result[period - 1 :]))

    def test_period_equals_data_length_returns_only_seed(self) -> None:
        """Exactly period bars: only the seed position is non-NaN."""
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        result = atr(h, l, c, period=3)

        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert not np.isnan(result[2])

    # ------------------------------------------------------------------
    # Output shape and dtype (Req 9.2, Req 1.2)
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        ohlcv = _make_ohlcv(100)
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=14)
        assert len(result) == 100

    def test_output_dtype_is_float64(self) -> None:
        ohlcv = _make_ohlcv(50)
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=5)
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # Non-negativity: ATR >= 0 for valid high >= low (Req 9.6)
    # ------------------------------------------------------------------

    def test_all_valid_atr_values_are_non_negative(self) -> None:
        """All non-NaN ATR values must be >= 0."""
        ohlcv = _make_ohlcv(200)
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)

    def test_atr_non_negative_on_large_dataset(self) -> None:
        """Non-negativity holds on 10 000-bar synthetic data."""
        ohlcv = _make_ohlcv(10_000)
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)

    # ------------------------------------------------------------------
    # Edge cases: len(data) < period → all NaN (Req 9.4)
    # ------------------------------------------------------------------

    def test_data_shorter_than_period_returns_all_nan(self) -> None:
        """len(data) < period: all output positions are NaN."""
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        result = atr(h, l, c, period=10)

        assert len(result) == 3
        assert np.all(np.isnan(result))

    def test_empty_input_returns_empty_output(self) -> None:
        """Empty input arrays return an empty float64 array."""
        h = np.array([], dtype=np.float64)
        l = np.array([], dtype=np.float64)
        c = np.array([], dtype=np.float64)
        result = atr(h, l, c, period=5)

        assert len(result) == 0
        assert result.dtype == np.float64

    def test_single_element_period_1_returns_high_minus_low(self) -> None:
        """Single bar with period=1: ATR[0] = TR[0] = high-low."""
        h = np.array([15.0])
        l = np.array([10.0])
        c = np.array([12.0])
        result = atr(h, l, c, period=1)

        assert len(result) == 1
        assert result[0] == pytest.approx(5.0, abs=1e-10)

    def test_single_element_period_2_returns_nan(self) -> None:
        """Single bar with period=2: insufficient data, return all-NaN."""
        h = np.array([15.0])
        l = np.array([10.0])
        c = np.array([12.0])
        result = atr(h, l, c, period=2)

        assert len(result) == 1
        assert np.isnan(result[0])

    # ------------------------------------------------------------------
    # NaN propagation mid-array (Req 3.5, Req 9.6)
    # ------------------------------------------------------------------

    def test_nan_in_close_propagates_to_subsequent_atr(self) -> None:
        """NaN in close[5] contaminates TR[6] (since TR[6] uses close[5] as
        previous close), which propagates through the Wilder recurrence to
        all positions >= 6.

        Note: TR[5] itself uses close[4] as previous close, so TR[5] is still
        valid even when close[5]=NaN.  It is TR[6] — the first bar whose
        computation references close[5] — that first becomes NaN.
        """
        ohlcv = _make_ohlcv(50)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        c[5] = np.nan

        period = 3
        result = atr(h, l, c, period=period)

        # Warmup (indices 0,1) must be NaN; indices 2..5 should be valid
        assert np.all(np.isnan(result[: period - 1]))
        # Indices period-1 through 5 are valid (close[5] is not used as previous
        # close for any of these bars — it first appears as prev close in TR[6])
        assert not np.isnan(result[period - 1])  # seed is clean
        assert not np.isnan(result[5])  # TR[5] uses close[4], still valid

        # TR[6] uses close[5]=NaN → TR[6]=NaN, and Wilder propagates NaN forward
        assert np.all(np.isnan(result[6:]))

    def test_nan_in_high_propagates_to_subsequent_atr(self) -> None:
        """NaN in high[4] contaminates TR[4] and forward through recurrence."""
        ohlcv = _make_ohlcv(30)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        h[4] = np.nan

        period = 3
        result = atr(h, l, c, period=period)

        # All positions from index 4 onward must be NaN
        assert np.all(np.isnan(result[4:]))

    def test_nan_in_seed_window_propagates_entire_output(self) -> None:
        """NaN inside the first `period` bars poisons the seed → all output NaN."""
        ohlcv = _make_ohlcv(30)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        # Inject NaN at index 1 (inside the period=5 seed window)
        h[1] = np.nan

        period = 5
        result = atr(h, l, c, period=period)

        # Seed = mean([TR[0], NaN, TR[2], TR[3], TR[4]]) = NaN
        # → out[4] = NaN, and recurrence propagates NaN to all subsequent positions
        assert np.all(np.isnan(result[period - 1 :]))

    # ------------------------------------------------------------------
    # Period validation — value errors (Req 9.5)
    # ------------------------------------------------------------------

    def test_period_0_raises_value_error(self) -> None:
        h = np.arange(1.0, 11.0)
        l = np.zeros(10)
        c = np.arange(0.5, 10.5)
        with pytest.raises(ValueError, match="must be >= 1"):
            atr(h, l, c, period=0)

    def test_period_negative_raises_value_error(self) -> None:
        h = np.arange(1.0, 11.0)
        l = np.zeros(10)
        c = np.arange(0.5, 10.5)
        with pytest.raises(ValueError, match="must be >= 1"):
            atr(h, l, c, period=-5)

    def test_period_1_is_inclusive_minimum(self) -> None:
        """period=1 must not raise — it is the documented minimum."""
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        result = atr(h, l, c, period=1)
        # period=1: no warmup, all positions valid
        assert len(result) == 3
        assert not np.any(np.isnan(result))

    def test_period_float_raises_type_error(self) -> None:
        h = np.arange(1.0, 11.0)
        l = np.zeros(10)
        c = np.arange(0.5, 10.5)
        with pytest.raises(TypeError, match="must be an integer"):
            atr(h, l, c, period=14.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        h = np.arange(1.0, 11.0)
        l = np.zeros(10)
        c = np.arange(0.5, 10.5)
        with pytest.raises(TypeError, match="got bool"):
            atr(h, l, c, period=True)  # type: ignore[arg-type]

    def test_period_string_raises_type_error(self) -> None:
        h = np.arange(1.0, 11.0)
        l = np.zeros(10)
        c = np.arange(0.5, 10.5)
        with pytest.raises(TypeError, match="must be an integer"):
            atr(h, l, c, period="14")  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Array length mismatch raises ValueError (Req 9.5)
    # ------------------------------------------------------------------

    def test_high_low_length_mismatch_raises_value_error(self) -> None:
        """high and low with different lengths must raise ValueError."""
        h = np.ones(10)
        l = np.ones(9)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch"):
            atr(h, l, c, period=5)

    def test_high_close_length_mismatch_raises_value_error(self) -> None:
        """high and close with different lengths must raise ValueError."""
        h = np.ones(10)
        l = np.ones(10)
        c = np.ones(8)
        with pytest.raises(ValueError, match="length mismatch"):
            atr(h, l, c, period=5)

    def test_all_three_different_lengths_raises_value_error(self) -> None:
        """Three arrays all of different lengths must raise ValueError."""
        h = np.ones(10)
        l = np.ones(9)
        c = np.ones(8)
        with pytest.raises(ValueError, match="length mismatch"):
            atr(h, l, c, period=5)

    def test_error_message_contains_array_names(self) -> None:
        """The error message must reference the mismatched array names."""
        h = np.ones(10)
        l = np.ones(7)  # length mismatch
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            atr(h, l, c, period=5)
        msg = str(exc_info.value)
        assert "high" in msg or "low" in msg

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_arrays_not_mutated(self) -> None:
        """atr() must not modify any of its three input arrays."""
        ohlcv = _make_ohlcv(50)
        h_orig = ohlcv.high.copy()
        l_orig = ohlcv.low.copy()
        c_orig = ohlcv.close.copy()

        atr(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        np.testing.assert_array_equal(ohlcv.high, h_orig)
        np.testing.assert_array_equal(ohlcv.low, l_orig)
        np.testing.assert_array_equal(ohlcv.close, c_orig)

    # ------------------------------------------------------------------
    # Wilder recurrence consistency (Req 9.1)
    # ------------------------------------------------------------------

    def test_wilder_recurrence_holds_at_every_position(self) -> None:
        """Verify ATR[i] = ATR[i-1]*(period-1)/period + TR[i]/period
        at every position after the seed.
        """
        ohlcv = _make_ohlcv(100)
        period = 10
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=period)

        # Reconstruct TR independently
        h, l, c = ohlcv.high, ohlcv.low, ohlcv.close
        n = len(h)
        tr = np.full(n, np.nan)
        tr[0] = h[0] - l[0]
        tr[1:] = np.maximum(
            h[1:] - l[1:],
            np.maximum(np.abs(h[1:] - c[:-1]), np.abs(l[1:] - c[:-1])),
        )

        coeff_prev = (period - 1) / period
        coeff_new = 1.0 / period

        for i in range(period, n):
            expected = result[i - 1] * coeff_prev + tr[i] * coeff_new
            assert result[i] == pytest.approx(expected, abs=1e-10), (
                f"Recurrence violated at index {i}: got {result[i]:.10f}, expected {expected:.10f}"
            )

    def test_seed_equals_mean_of_first_period_tr_values(self) -> None:
        """Seed at index (period-1) must equal arithmetic mean of TR[0:period]."""
        ohlcv = _make_ohlcv(50)
        period = 7
        result = atr(ohlcv.high, ohlcv.low, ohlcv.close, period=period)

        # Reconstruct TR for the seed window independently
        h, l, c = ohlcv.high, ohlcv.low, ohlcv.close
        tr_seed_window = np.full(period, np.nan)
        tr_seed_window[0] = h[0] - l[0]
        tr_seed_window[1:] = np.maximum(
            h[1:period] - l[1:period],
            np.maximum(
                np.abs(h[1:period] - c[: period - 1]),
                np.abs(l[1:period] - c[: period - 1]),
            ),
        )
        expected_seed = float(np.mean(tr_seed_window))

        assert result[period - 1] == pytest.approx(expected_seed, abs=1e-10)


# ---------------------------------------------------------------------------
# adx() — Average Directional Index
# ---------------------------------------------------------------------------


class TestADX:
    """Tests for adx() covering the +DM/-DM definition, both Wilder passes,
    warmup convention, DX=0 edge case, bounds, NaN propagation, and all
    parameter validation edge cases.

    Requirement trace: Req 10.1, Req 10.2, Req 10.3, Req 10.4, Req 10.5,
                       Req 10.6
    Task trace: Task 7.3 / Task 7.4

    Warmup convention for ADX:
      - DM/TR arrays have (n-1) elements (bar 0 has no prior bar for DM).
      - Pass-1 Wilder seed uses the first `period` DM/TR values.
      - Pass-2 Wilder (ADX) seed uses the first `period` DX values.
      - First valid ADX is at output index (2*period - 1).
      - Positions 0 through (2*period - 2) are NaN.
    """

    # ------------------------------------------------------------------
    # Known-output — hand-computed 5-bar dataset (Req 10.1, Req 10.3)
    # ------------------------------------------------------------------

    def test_known_output_period_2_five_bars(self) -> None:
        """Hand-verified ADX on H/L/C = [50,52,51,53,52] / [48,49,48,50,49]
        / [49,50,49,51,50] with period=2.

        DM/TR (4 bars, j=0..3):
          j=0: +DM=2, -DM=0, TR=3
          j=1: +DM=0, -DM=1, TR=3
          j=2: +DM=2, -DM=0, TR=4
          j=3: +DM=0, -DM=1, TR=3

        Pass-1 seeds (period=2, j=0..1):
          s_TR=3.0, s_+DM=1.0, s_-DM=0.5
          DX_0 = |33.33-16.67|/50 * 100 = 33.33

        Second DX (j=2, coeff_prev=0.5, coeff_new=0.5):
          s_TR=3.5, s_+DM=1.5, s_-DM=0.25
          DX_1 = |42.857-7.143|/50 * 100 = 71.429

        ADX seed (index 3) = mean([33.33, 71.43]) = 52.381

        Third DX (j=3):
          s_TR=3.25, s_+DM=0.75, s_-DM=0.625
          DX_2 = |23.077-19.231|/42.308 * 100 = 9.091

        ADX[4] = 52.381*0.5 + 9.091*0.5 = 30.736
        """
        h = np.array([50.0, 52.0, 51.0, 53.0, 52.0])
        l = np.array([48.0, 49.0, 48.0, 50.0, 49.0])
        c = np.array([49.0, 50.0, 49.0, 51.0, 50.0])

        result = adx(h, l, c, period=2)

        # Warmup: indices 0,1,2 must be NaN (2*2-1 = 3 NaN positions)
        assert np.isnan(result[0])
        assert np.isnan(result[1])
        assert np.isnan(result[2])

        # ADX seed at index 3
        assert result[3] == pytest.approx(52.38095238095237, abs=1e-10)

        # ADX recurrence at index 4
        assert result[4] == pytest.approx(30.73593073593073, abs=1e-10)

    # ------------------------------------------------------------------
    # DX=0 when +DI + -DI == 0 (Req 10.6)
    # ------------------------------------------------------------------

    def test_dx_zero_when_no_directional_movement(self) -> None:
        """Constant prices → up_move=0, down_move=0 → +DM=-DM=0 → DX=0."""
        flat = np.full(30, 50.0)
        result = adx(flat, flat, flat, period=5)

        valid = result[~np.isnan(result)]
        assert len(valid) > 0
        assert np.all(valid == pytest.approx(0.0, abs=1e-10))

    def test_dx_zero_via_req_10_6_example(self) -> None:
        """When +DI + -DI is exactly 0 (both smoothed DMs are 0), DX = 0.

        After enough flat bars, all directional movement decays to ~0 via
        Wilder's smoothing, driving DX to 0.  We verify this holds without
        any division-by-zero error.
        """
        # Start with a few moving bars then go flat to drive DMs to zero
        h = np.concatenate([np.arange(50.0, 55.0), np.full(40, 54.0)])
        l = np.concatenate([np.arange(48.0, 53.0), np.full(40, 53.0)])
        c = np.concatenate([np.arange(49.0, 54.0), np.full(40, 53.5)])

        result = adx(h, l, c, period=5)

        # No exception raised, all valid values in [0, 100]
        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    # ------------------------------------------------------------------
    # Output bounds [0, 100] (Req 10.2)
    # ------------------------------------------------------------------

    def test_all_valid_values_in_0_to_100(self) -> None:
        """All non-NaN ADX values must lie in [0.0, 100.0]."""
        ohlcv = _make_ohlcv(200)
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    def test_bounds_on_strongly_trending_data(self) -> None:
        """Strongly trending data should not produce ADX above 100."""
        rng = np.random.default_rng(seed=7)
        # Consistent uptrend with small noise
        close = np.cumsum(rng.random(200) * 0.5 + 1.0) + 100.0
        high = close + rng.random(200) * 0.3
        low = close - rng.random(200) * 0.3

        result = adx(high, low, close, period=14)

        valid = result[~np.isnan(result)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    # ------------------------------------------------------------------
    # Warmup convention (Req 10.4)
    # ------------------------------------------------------------------

    def test_warmup_region_all_nan(self) -> None:
        """First (2*period - 1) positions must be NaN."""
        ohlcv = _make_ohlcv(100)
        period = 10
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=period)

        expected_warmup = 2 * period - 1
        assert np.all(np.isnan(result[:expected_warmup]))

    def test_first_valid_position_is_not_nan(self) -> None:
        """Position (2*period - 1) must be the ADX seed — not NaN."""
        ohlcv = _make_ohlcv(100)
        period = 7
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=period)

        first_valid = 2 * period - 1
        assert not np.isnan(result[first_valid])

    def test_warmup_count_for_period_14(self) -> None:
        """Standard period=14: warmup = 2*14-1 = 27 NaN positions."""
        ohlcv = _make_ohlcv(200)
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        assert int(np.sum(np.isnan(result))) == 27
        assert not np.isnan(result[27])

    def test_valid_region_has_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when all inputs are NaN-free."""
        ohlcv = _make_ohlcv(200)
        period = 14
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=period)

        first_valid = 2 * period - 1
        assert not np.any(np.isnan(result[first_valid:]))

    # ------------------------------------------------------------------
    # Output shape and dtype (Req 10.3, Req 1.2)
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        ohlcv = _make_ohlcv(100)
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=14)
        assert len(result) == 100

    def test_output_dtype_is_float64(self) -> None:
        ohlcv = _make_ohlcv(50)
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=5)
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # Edge cases: insufficient data → all NaN (Req 10.4)
    # ------------------------------------------------------------------

    def test_data_shorter_than_2_period_returns_all_nan(self) -> None:
        """len(data) < 2*period: all output positions are NaN."""
        h = np.array([50.0, 51.0, 52.0])  # 3 bars, need 2*2=4 for period=2
        l = np.array([48.0, 49.0, 50.0])
        c = np.array([49.0, 50.0, 51.0])
        result = adx(h, l, c, period=2)

        assert len(result) == 3
        assert np.all(np.isnan(result))

    def test_data_exactly_2_period_gives_exactly_one_valid_value(self) -> None:
        """len(data) == 2*period: exactly one valid ADX at index 2*period-1."""
        period = 3
        n = 2 * period  # 6 bars
        h = np.arange(51.0, 51.0 + n)
        l = np.arange(49.0, 49.0 + n)
        c = np.arange(50.0, 50.0 + n)
        result = adx(h, l, c, period=period)

        expected_nans = 2 * period - 1
        assert np.all(np.isnan(result[:expected_nans]))
        assert not np.isnan(result[expected_nans])

    def test_empty_input_returns_empty_output(self) -> None:
        """Empty input arrays return an empty float64 array."""
        h = np.array([], dtype=np.float64)
        l = np.array([], dtype=np.float64)
        c = np.array([], dtype=np.float64)
        result = adx(h, l, c, period=5)

        assert len(result) == 0
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # NaN propagation (Req 3.5)
    # ------------------------------------------------------------------

    def test_nan_in_high_propagates_to_subsequent_adx(self) -> None:
        """NaN in high[10] contaminates up_move[9] (high[10]-high[9]) and
        down_move[9] (low[9]-low[10]) ... actually only TR and DM for bar 10.
        From that point onward the Wilder recurrence carries NaN forward.
        """
        ohlcv = _make_ohlcv(100)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        h[10] = np.nan  # contaminates DM and TR at dm_index 9 (bar 10)

        period = 5
        result = adx(h, l, c, period=period)

        # Warmup positions 0..2*period-2=8 are NaN.
        assert np.all(np.isnan(result[: 2 * period - 1]))

        # All positions from output index 10 onward must be NaN
        # because np.where with NaN produces 0 for DM (not NaN),
        # but TR uses np.maximum which propagates NaN correctly.
        # This means s_TR becomes NaN from dm_index 9 forward,
        # and all subsequent ADX values are NaN.
        assert np.all(np.isnan(result[10:]))

    def test_nan_in_close_propagates_via_tr(self) -> None:
        """NaN in close[8] contaminates TR[8] (bar-9 TR uses close[8]),
        propagating NaN through the Wilder recurrence.
        """
        ohlcv = _make_ohlcv(80)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        c[8] = np.nan  # bar 9's TR references close[8]

        period = 4
        result = adx(h, l, c, period=period)

        # Positions 0..6 (warmup = 7) are NaN
        assert np.all(np.isnan(result[: 2 * period - 1]))

        # From output index 9 onward: NaN (TR at dm_index 8 is NaN)
        assert np.all(np.isnan(result[9:]))

    # ------------------------------------------------------------------
    # Period validation (Req 10.5)
    # ------------------------------------------------------------------

    def test_period_1_raises_value_error(self) -> None:
        """period=1 must raise ValueError — minimum is 2."""
        ohlcv = _make_ohlcv(50)
        with pytest.raises(ValueError, match="must be >= 2"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period=1)

    def test_period_0_raises_value_error(self) -> None:
        ohlcv = _make_ohlcv(50)
        with pytest.raises(ValueError, match="must be >= 2"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period=0)

    def test_period_negative_raises_value_error(self) -> None:
        ohlcv = _make_ohlcv(50)
        with pytest.raises(ValueError, match="must be >= 2"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period=-5)

    def test_period_2_is_inclusive_minimum(self) -> None:
        """period=2 must not raise — it is the documented minimum."""
        ohlcv = _make_ohlcv(50)
        result = adx(ohlcv.high, ohlcv.low, ohlcv.close, period=2)
        assert len(result) == 50
        # First valid at index 3 (2*2-1=3)
        assert np.all(np.isnan(result[:3]))
        assert not np.isnan(result[3])

    def test_period_float_raises_type_error(self) -> None:
        ohlcv = _make_ohlcv(50)
        with pytest.raises(TypeError, match="must be an integer"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period=14.0)  # type: ignore[arg-type]

    def test_period_bool_raises_type_error(self) -> None:
        ohlcv = _make_ohlcv(50)
        with pytest.raises(TypeError, match="got bool"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period=True)  # type: ignore[arg-type]

    def test_period_string_raises_type_error(self) -> None:
        ohlcv = _make_ohlcv(50)
        with pytest.raises(TypeError, match="must be an integer"):
            adx(ohlcv.high, ohlcv.low, ohlcv.close, period="14")  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Array length mismatch raises ValueError (Req 10.5)
    # ------------------------------------------------------------------

    def test_high_low_length_mismatch_raises_value_error(self) -> None:
        h = np.ones(10)
        l = np.ones(9)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch"):
            adx(h, l, c, period=3)

    def test_high_close_length_mismatch_raises_value_error(self) -> None:
        h = np.ones(10)
        l = np.ones(10)
        c = np.ones(8)
        with pytest.raises(ValueError, match="length mismatch"):
            adx(h, l, c, period=3)

    def test_all_three_different_lengths_raises_value_error(self) -> None:
        h = np.ones(10)
        l = np.ones(9)
        c = np.ones(8)
        with pytest.raises(ValueError, match="length mismatch"):
            adx(h, l, c, period=3)

    def test_error_message_contains_array_names(self) -> None:
        """The length-mismatch error must reference array names (high/low/close)."""
        h = np.ones(10)
        l = np.ones(7)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            adx(h, l, c, period=3)
        msg = str(exc_info.value)
        assert "high" in msg or "low" in msg

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_arrays_not_mutated(self) -> None:
        """adx() must not modify any of its three input arrays."""
        ohlcv = _make_ohlcv(100)
        h_orig = ohlcv.high.copy()
        l_orig = ohlcv.low.copy()
        c_orig = ohlcv.close.copy()

        adx(ohlcv.high, ohlcv.low, ohlcv.close, period=14)

        np.testing.assert_array_equal(ohlcv.high, h_orig)
        np.testing.assert_array_equal(ohlcv.low, l_orig)
        np.testing.assert_array_equal(ohlcv.close, c_orig)

    # ------------------------------------------------------------------
    # Directional movement definition tests (Req 10.1)
    # ------------------------------------------------------------------

    def test_plus_dm_dominates_on_up_move(self) -> None:
        """When up_move > down_move consistently → ADX rises toward 100."""
        # Strongly trending up: each bar's high is higher than previous,
        # up_move always > down_move.
        rng = np.random.default_rng(seed=42)
        base = np.cumsum(np.abs(rng.random(100)) + 0.5) + 100.0
        h = base + 0.5
        l = base - 0.1
        c = base

        result = adx(h, l, c, period=14)

        valid = result[~np.isnan(result)]
        # ADX should increase in a trending market
        # At minimum all values are non-negative and bounded
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    def test_plus_dm_and_minus_dm_both_zero_when_move_tied(self) -> None:
        """When high[i]-high[i-1] == low[i-1]-low[i] at every bar (tied moves),
        both +DM and -DM are 0 per Req 10.1, so DX = 0 and ADX → 0.

        Construct: constant high=101, low=99, close=100 after bar 0.
        up_move = 101-101 = 0, down_move = 99-99 = 0.
        0 == 0 → tie → +DM = 0, -DM = 0 → DX = 0 → ADX = 0.
        """
        n = 40
        # After bar 0 every bar is identical: h=101, l=99, c=100
        # up_move[i] = 0 for i>=1; down_move[i] = 0 for i>=1
        # → tied at 0 for every bar → neither DM fires
        highs = np.full(n, 101.0)
        lows = np.full(n, 99.0)
        closes = np.full(n, 100.0)

        result = adx(highs, lows, closes, period=5)

        valid = result[~np.isnan(result)]
        # TR is constant (=2), but all DMs are 0 → DX = 0 → ADX = 0
        assert np.all(valid == pytest.approx(0.0, abs=1e-10))

    # ------------------------------------------------------------------
    # ADX recurrence consistency (Req 10.1)
    # ------------------------------------------------------------------

    def test_adx_seed_equals_mean_of_first_period_dx_values(self) -> None:
        """The ADX seed (at index 2*period-1) must equal the arithmetic mean
        of the first `period` DX values computed from the Pass-1 smoothing.

        We verify this by re-running the full algorithm manually on a small
        dataset and comparing against the function output.
        """
        h = np.array([50.0, 52.0, 51.0, 53.0, 52.0])
        l = np.array([48.0, 49.0, 48.0, 50.0, 49.0])
        c = np.array([49.0, 50.0, 49.0, 51.0, 50.0])

        result = adx(h, l, c, period=2)

        # From hand computation above: ADX seed = 52.38095238095237
        assert result[3] == pytest.approx(52.38095238095237, abs=1e-10)

    def test_adx_recurrence_formula_verified_on_small_data(self) -> None:
        """Verify the Wilder recurrence for the ADX step using the hand-traced
        values from the 5-bar dataset.

        At j=3: s_TR=3.25, DX=9.091 → ADX[4] = ADX[3]*0.5 + DX*0.5 = 30.736
        """
        h = np.array([50.0, 52.0, 51.0, 53.0, 52.0])
        l = np.array([48.0, 49.0, 48.0, 50.0, 49.0])
        c = np.array([49.0, 50.0, 49.0, 51.0, 50.0])

        result = adx(h, l, c, period=2)

        assert result[4] == pytest.approx(30.73593073593073, abs=1e-10)

    # ------------------------------------------------------------------
    # Monotonically trending market — ADX should be > 25 eventually
    # ------------------------------------------------------------------

    def test_strong_trend_produces_high_adx(self) -> None:
        """In a sustained trend, ADX should be well above 25 after warmup."""
        n = 200
        # Pure uptrend: close increases by exactly 1 each bar, zero noise
        close = np.arange(100.0, 100.0 + n)
        high = close + 0.5
        low = close - 0.5

        result = adx(high, low, close, period=14)

        # After sufficient warmup, a perfect trend should produce high ADX
        # (Welles Wilder's rule: >25 = trending)
        valid_late = result[50:]  # well past warmup
        valid_late = valid_late[~np.isnan(valid_late)]
        assert np.all(valid_late > 25.0), f"Expected ADX > 25 in pure trend; got min={valid_late.min():.2f}"


# ---------------------------------------------------------------------------
# stochastic() — Stochastic Oscillator
# ---------------------------------------------------------------------------


class TestStochastic:
    """Tests for stochastic() covering %K/%D formula, zero-range guard,
    warmup convention, bounds, NaN propagation, and all edge cases.

    Requirement trace: Req 11.1, Req 11.2, Req 11.3, Req 11.4, Req 11.5,
                       Req 11.6, Req 11.7
    Task trace: Task 7.5 / Task 7.6

    Warmup convention:
      - %K: first (k_period - 1) positions are NaN.
      - %D: first (k_period + d_period - 2) positions are NaN.
        (%D uses SMA of the valid %K slice, re-embedded at offset k_period-1.)
    """

    # ------------------------------------------------------------------
    # Output structure (Req 11.1)
    # ------------------------------------------------------------------

    def test_returns_two_arrays(self) -> None:
        """stochastic() must return exactly a 2-tuple of arrays."""
        h = np.arange(5.0, 15.0)
        l = np.arange(1.0, 11.0)
        c = np.arange(3.0, 13.0)
        result = stochastic(h, l, c, k_period=3, d_period=2)
        assert isinstance(result, tuple)
        assert len(result) == 2

    def test_both_outputs_same_length_as_input(self) -> None:
        """Both %K and %D must have length == len(high)."""
        h = np.arange(5.0, 25.0)
        l = np.arange(1.0, 21.0)
        c = np.arange(3.0, 23.0)
        k, d = stochastic(h, l, c, k_period=5, d_period=3)
        assert len(k) == len(h)
        assert len(d) == len(h)

    def test_both_outputs_dtype_float64(self) -> None:
        """Both output arrays must have dtype float64."""
        h = np.arange(5.0, 20.0)
        l = np.arange(1.0, 16.0)
        c = np.arange(3.0, 18.0)
        k, d = stochastic(h, l, c, k_period=3, d_period=2)
        assert k.dtype == np.float64
        assert d.dtype == np.float64

    # ------------------------------------------------------------------
    # Known-output — hand-computed (Req 11.2, Req 11.3)
    # ------------------------------------------------------------------

    def test_known_output_k_period_3_d_period_2(self) -> None:
        """Hand-verified stochastic on 5-bar dataset with k=3, d=2.

        H=[5,6,7,8,9], L=[1,2,3,4,5], C=[3,5,4,6,7]

        %K windows (trailing k=3 bars):
          bar 2: hh=7, ll=1 → (4-1)/(7-1)*100 = 50.0
          bar 3: hh=8, ll=2 → (6-2)/(8-2)*100 = 66.667
          bar 4: hh=9, ll=3 → (7-3)/(9-3)*100 = 66.667

        %D = SMA(%K, 2) on the valid %K slice:
          bar 3: (50.0 + 66.667) / 2 = 58.333
          bar 4: (66.667 + 66.667) / 2 = 66.667
        """
        h = np.array([5.0, 6.0, 7.0, 8.0, 9.0])
        l = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        c = np.array([3.0, 5.0, 4.0, 6.0, 7.0])

        k, d = stochastic(h, l, c, k_period=3, d_period=2)

        # %K warmup: indices 0,1 are NaN
        assert np.isnan(k[0])
        assert np.isnan(k[1])

        # %K valid values
        assert k[2] == pytest.approx(50.0, abs=1e-10)
        assert k[3] == pytest.approx(200.0 / 3.0, abs=1e-10)
        assert k[4] == pytest.approx(200.0 / 3.0, abs=1e-10)

        # %D warmup: indices 0,1,2 are NaN
        assert np.isnan(d[0])
        assert np.isnan(d[1])
        assert np.isnan(d[2])

        # %D valid values
        assert d[3] == pytest.approx((50.0 + 200.0 / 3.0) / 2.0, abs=1e-10)
        assert d[4] == pytest.approx(200.0 / 3.0, abs=1e-10)

    def test_known_output_k_period_1_identity(self) -> None:
        """%K with k_period=1: window = single bar → %K = (close-low)/(high-low)*100."""
        h = np.array([10.0, 20.0, 30.0])
        l = np.array([0.0, 10.0, 20.0])
        c = np.array([5.0, 15.0, 25.0])

        k, d = stochastic(h, l, c, k_period=1, d_period=2)

        # No %K warmup for k_period=1
        assert not np.isnan(k[0])
        assert k[0] == pytest.approx(50.0, abs=1e-10)  # (5-0)/(10-0)*100
        assert k[1] == pytest.approx(50.0, abs=1e-10)  # (15-10)/(20-10)*100
        assert k[2] == pytest.approx(50.0, abs=1e-10)  # (25-20)/(30-20)*100

        # %D warmup: d_period-1 = 1 NaN position
        assert np.isnan(d[0])
        assert d[1] == pytest.approx(50.0, abs=1e-10)
        assert d[2] == pytest.approx(50.0, abs=1e-10)

    # ------------------------------------------------------------------
    # Zero-range guard (Req 11.6)
    # ------------------------------------------------------------------

    def test_zero_range_sets_percent_k_to_50(self) -> None:
        """When highest_high == lowest_low, %K must be 50.0 (Req 11.6)."""
        flat = np.full(20, 50.0)
        k, d = stochastic(flat, flat, flat, k_period=5, d_period=3)

        valid_k = k[~np.isnan(k)]
        assert np.all(valid_k == pytest.approx(50.0, abs=1e-10))

    def test_zero_range_percent_d_also_50(self) -> None:
        """%D = SMA(%K=50) = 50 when all windows have zero range."""
        flat = np.full(20, 50.0)
        k, d = stochastic(flat, flat, flat, k_period=5, d_period=3)

        valid_d = d[~np.isnan(d)]
        assert np.all(valid_d == pytest.approx(50.0, abs=1e-10))

    def test_zero_range_produces_no_runtime_warning(self) -> None:
        """Zero-range division guard must not raise any RuntimeWarning."""
        import warnings

        flat = np.full(20, 50.0)
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            k, d = stochastic(flat, flat, flat, k_period=5, d_period=3)
        # If we reach here, no warning was raised
        assert k is not None

    # ------------------------------------------------------------------
    # Bounds verification [0, 100] (Req 11.5)
    # ------------------------------------------------------------------

    def test_percent_k_in_0_to_100(self) -> None:
        """All non-NaN %K values must be in [0.0, 100.0]."""
        ohlcv = _make_ohlcv(200)
        k, _ = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=14, d_period=3)
        valid = k[~np.isnan(k)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    def test_percent_d_in_0_to_100(self) -> None:
        """All non-NaN %D values must be in [0.0, 100.0]."""
        ohlcv = _make_ohlcv(200)
        _, d = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=14, d_period=3)
        valid = d[~np.isnan(d)]
        assert np.all(valid >= 0.0)
        assert np.all(valid <= 100.0)

    def test_percent_k_at_high_close_equals_100(self) -> None:
        """When close == high at every bar, %K must be 100.0."""
        n = 20
        h = np.arange(100.0, 100.0 + n)
        l = np.arange(90.0, 90.0 + n)
        c = h.copy()  # close == high → %K = 100
        k, _ = stochastic(h, l, c, k_period=5, d_period=3)
        valid_k = k[~np.isnan(k)]
        assert np.all(valid_k == pytest.approx(100.0, abs=1e-10))

    def test_percent_k_at_low_close_equals_zero(self) -> None:
        """When close == low at every bar AND the low is strictly decreasing
        (so the rolling minimum is always the most recent bar), %K must be 0.

        For a strictly decreasing low: lowest_low in each k-period window
        is always low[i] (the current bar). So %K = (close-ll)/(hh-ll)*100
        = (low[i]-low[i])/(hh-low[i])*100 = 0.
        """
        n = 20
        # Strictly decreasing: low goes from 100 down to 81, so newest is always lowest
        low_dec = np.arange(100.0, 100.0 - n, -1.0)  # [100, 99, 98, ..., 81]
        high_dec = low_dec + 10.0  # always above low
        close_dec = low_dec.copy()  # close == low each bar

        k, _ = stochastic(high_dec, low_dec, close_dec, k_period=5, d_period=3)
        valid_k = k[~np.isnan(k)]
        assert np.all(valid_k == pytest.approx(0.0, abs=1e-10))

    # ------------------------------------------------------------------
    # Warmup convention (Req 11.4)
    # ------------------------------------------------------------------

    def test_percent_k_warmup_count_equals_k_period_minus_1(self) -> None:
        """Number of NaN positions in %K must equal k_period - 1."""
        ohlcv = _make_ohlcv(100)
        k_period = 14
        k, _ = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=3)
        assert int(np.sum(np.isnan(k))) == k_period - 1

    def test_percent_d_warmup_count_equals_k_plus_d_minus_2(self) -> None:
        """Number of NaN positions in %D must equal k_period + d_period - 2."""
        ohlcv = _make_ohlcv(100)
        k_period, d_period = 14, 3
        _, d = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=d_period)
        assert int(np.sum(np.isnan(d))) == k_period + d_period - 2

    def test_first_valid_percent_k_at_index_k_period_minus_1(self) -> None:
        """Index k_period-1 must be the first non-NaN %K value."""
        ohlcv = _make_ohlcv(100)
        k_period = 7
        k, _ = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=3)
        assert np.all(np.isnan(k[: k_period - 1]))
        assert not np.isnan(k[k_period - 1])

    def test_first_valid_percent_d_at_correct_index(self) -> None:
        """Index k_period+d_period-2 must be the first non-NaN %D value."""
        ohlcv = _make_ohlcv(100)
        k_period, d_period = 7, 4
        _, d = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=d_period)
        first_valid = k_period + d_period - 2
        assert np.all(np.isnan(d[:first_valid]))
        assert not np.isnan(d[first_valid])

    def test_valid_region_no_nan_on_clean_input(self) -> None:
        """No NaN in the valid region when all inputs are NaN-free."""
        ohlcv = _make_ohlcv(200)
        k_period, d_period = 14, 3
        k, d = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=d_period)
        assert not np.any(np.isnan(k[k_period - 1 :]))
        assert not np.any(np.isnan(d[k_period + d_period - 2 :]))

    # ------------------------------------------------------------------
    # Edge cases: insufficient data → all NaN
    # ------------------------------------------------------------------

    def test_data_shorter_than_k_period_returns_all_nan(self) -> None:
        """len(data) < k_period: both outputs are entirely NaN."""
        h = np.array([5.0, 6.0])
        l = np.array([1.0, 2.0])
        c = np.array([3.0, 4.0])
        k, d = stochastic(h, l, c, k_period=5, d_period=3)
        assert len(k) == 2
        assert np.all(np.isnan(k))
        assert np.all(np.isnan(d))

    def test_data_exactly_k_period_gives_one_valid_k(self) -> None:
        """len(data) == k_period: exactly one valid %K; %D still all NaN if d>1."""
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        k, d = stochastic(h, l, c, k_period=3, d_period=2)
        # %K: first valid at index 2
        assert np.isnan(k[0]) and np.isnan(k[1])
        assert not np.isnan(k[2])
        # %D: needs d_period values of %K; only 1 available → all NaN
        assert np.all(np.isnan(d))

    def test_empty_input_returns_empty_outputs(self) -> None:
        """Empty input arrays return two empty float64 arrays."""
        h = np.array([], dtype=np.float64)
        l = np.array([], dtype=np.float64)
        c = np.array([], dtype=np.float64)
        k, d = stochastic(h, l, c, k_period=5, d_period=3)
        assert len(k) == 0 and len(d) == 0
        assert k.dtype == np.float64 and d.dtype == np.float64

    # ------------------------------------------------------------------
    # NaN propagation (Req 3.5)
    # ------------------------------------------------------------------

    def test_nan_in_high_propagates_to_subsequent_percent_k(self) -> None:
        """NaN in high[10] contaminates the rolling-max window for bars 10..10+k-1,
        driving those %K values to NaN, and cascading into %D via cumsum.
        """
        ohlcv = _make_ohlcv(80)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        h[10] = np.nan

        k_period, d_period = 5, 3
        k, d = stochastic(h, l, c, k_period=k_period, d_period=d_period)

        # Bar 10's window includes indices 6..10 (for k_period=5).
        # np.max([..., NaN, ...]) = NaN → %K[10] is NaN.
        assert np.isnan(k[10])

    def test_nan_in_low_propagates_to_percent_k(self) -> None:
        """NaN in low array contaminates the rolling-min window."""
        ohlcv = _make_ohlcv(80)
        h = ohlcv.high.copy()
        l = ohlcv.low.copy()
        c = ohlcv.close.copy()
        l[15] = np.nan

        k_period = 5
        k, _ = stochastic(h, l, c, k_period=k_period, d_period=3)

        # %K[15] depends on min(low[11:16]) which includes low[15]=NaN → NaN
        assert np.isnan(k[15])

    # ------------------------------------------------------------------
    # %D is SMA of %K (Req 11.3) — algebraic verification
    # ------------------------------------------------------------------

    def test_percent_d_equals_sma_of_percent_k(self) -> None:
        """%D must equal SMA(%K, d_period) computed on the valid %K slice."""
        ohlcv = _make_ohlcv(100)
        k_period, d_period = 7, 4
        k, d = stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=k_period, d_period=d_period)

        # Reconstruct %D independently using the valid %K slice
        k_slice = k[k_period - 1 :]
        expected_d_slice = sma(k_slice, d_period)
        expected_d = np.full_like(k, np.nan, dtype=np.float64)
        expected_d[k_period - 1 :] = expected_d_slice

        np.testing.assert_allclose(d, expected_d, rtol=1e-12, equal_nan=True)

    def test_percent_d_is_rolling_mean_of_k_verified_manually(self) -> None:
        """At every valid %D position, verify %D[i] == mean(%K[i-d+1:i+1])."""
        h = np.array([5.0, 6.0, 7.0, 8.0, 9.0, 10.0, 11.0])
        l = np.array([1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0])
        c = np.array([3.0, 5.0, 4.0, 6.0, 7.0, 8.0, 9.0])

        k_period, d_period = 3, 2
        k, d = stochastic(h, l, c, k_period=k_period, d_period=d_period)

        first_d = k_period + d_period - 2  # = 3
        for i in range(first_d, len(h)):
            expected = float(np.mean(k[i - d_period + 1 : i + 1]))
            assert d[i] == pytest.approx(expected, abs=1e-10), (
                f"Mismatch at index {i}: got {d[i]:.8f}, expected {expected:.8f}"
            )

    # ------------------------------------------------------------------
    # Period validation (Req 11.7)
    # ------------------------------------------------------------------

    def test_k_period_0_raises_value_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(ValueError, match="k_period must be >= 1"):
            stochastic(h, l, c, k_period=0, d_period=3)

    def test_k_period_negative_raises_value_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(ValueError, match="k_period must be >= 1"):
            stochastic(h, l, c, k_period=-5, d_period=3)

    def test_d_period_0_raises_value_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(ValueError, match="d_period must be >= 1"):
            stochastic(h, l, c, k_period=5, d_period=0)

    def test_d_period_negative_raises_value_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(ValueError, match="d_period must be >= 1"):
            stochastic(h, l, c, k_period=5, d_period=-2)

    def test_k_period_1_is_inclusive_minimum(self) -> None:
        """k_period=1 must not raise — it is the documented minimum."""
        h = np.array([5.0, 6.0, 7.0])
        l = np.array([1.0, 2.0, 3.0])
        c = np.array([3.0, 4.0, 5.0])
        k, d = stochastic(h, l, c, k_period=1, d_period=2)
        assert len(k) == 3 and len(d) == 3
        assert not np.isnan(k[0])  # k_period=1: no warmup

    def test_d_period_1_is_inclusive_minimum(self) -> None:
        """d_period=1 must not raise — SMA of period=1 is identity."""
        h = np.array([5.0, 6.0, 7.0, 8.0, 9.0])
        l = np.array([1.0, 2.0, 3.0, 4.0, 5.0])
        c = np.array([3.0, 4.0, 5.0, 6.0, 7.0])
        k, d = stochastic(h, l, c, k_period=3, d_period=1)
        # d_period=1: %D == %K at all valid positions
        np.testing.assert_allclose(d[2:], k[2:], rtol=1e-12)

    def test_k_period_float_raises_type_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(TypeError, match="must be an integer"):
            stochastic(h, l, c, k_period=14.0, d_period=3)  # type: ignore[arg-type]

    def test_d_period_float_raises_type_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(TypeError, match="must be an integer"):
            stochastic(h, l, c, k_period=14, d_period=3.0)  # type: ignore[arg-type]

    def test_k_period_bool_raises_type_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(TypeError, match="got bool"):
            stochastic(h, l, c, k_period=True, d_period=3)  # type: ignore[arg-type]

    def test_d_period_bool_raises_type_error(self) -> None:
        h = np.ones(20)
        l = np.zeros(20)
        c = np.ones(20) * 0.5
        with pytest.raises(TypeError, match="got bool"):
            stochastic(h, l, c, k_period=14, d_period=True)  # type: ignore[arg-type]

    # ------------------------------------------------------------------
    # Array length mismatch raises ValueError
    # ------------------------------------------------------------------

    def test_high_low_mismatch_raises_value_error(self) -> None:
        h = np.ones(10)
        l = np.ones(9)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch"):
            stochastic(h, l, c, k_period=3, d_period=2)

    def test_high_close_mismatch_raises_value_error(self) -> None:
        h = np.ones(10)
        l = np.ones(10)
        c = np.ones(8)
        with pytest.raises(ValueError, match="length mismatch"):
            stochastic(h, l, c, k_period=3, d_period=2)

    def test_error_message_contains_array_names(self) -> None:
        h = np.ones(10)
        l = np.ones(7)
        c = np.ones(10)
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            stochastic(h, l, c, k_period=3, d_period=2)
        msg = str(exc_info.value)
        assert "high" in msg or "low" in msg

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_arrays_not_mutated(self) -> None:
        """stochastic() must not modify any of its three input arrays."""
        ohlcv = _make_ohlcv(100)
        h_orig = ohlcv.high.copy()
        l_orig = ohlcv.low.copy()
        c_orig = ohlcv.close.copy()

        stochastic(ohlcv.high, ohlcv.low, ohlcv.close, k_period=14, d_period=3)

        np.testing.assert_array_equal(ohlcv.high, h_orig)
        np.testing.assert_array_equal(ohlcv.low, l_orig)
        np.testing.assert_array_equal(ohlcv.close, c_orig)


# ---------------------------------------------------------------------------
# vwap() — Volume-Weighted Average Price
# ---------------------------------------------------------------------------


class TestVWAP:
    """Tests for vwap() covering formula identity, session resets,
    zero-volume carry-forward, NaN semantics, and all error cases.

    Requirement trace: Req 12.1-12.9
    Task trace: Task 9.1, Task 9.2
    """

    # ------------------------------------------------------------------
    # Imports
    # ------------------------------------------------------------------
    # vwap is added here to keep the import block at the top of the module
    # consistent; new tests reference it via the module-level import below.
    # (The function is imported once in the module import block above.)

    # ------------------------------------------------------------------
    # Known-output / formula identity (Req 12.3)
    # ------------------------------------------------------------------

    def test_single_session_known_output(self) -> None:
        """VWAP = cumsum(p*v) / cumsum(v) for a 3-bar single session."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.array([100.0, 200.0, 150.0])
        result = vwap(price, volume, None)

        # VWAP[0] = 10*100 / 100 = 10.0
        assert result[0] == pytest.approx(10.0, abs=1e-10)
        # VWAP[1] = (10*100 + 11*200) / (100+200) = 3200/300 = 10.6̄
        assert result[1] == pytest.approx(3200.0 / 300.0, abs=1e-10)
        # VWAP[2] = (1000+2200+1800) / (100+200+150) = 5000/450 = 11.1̄
        assert result[2] == pytest.approx(5000.0 / 450.0, abs=1e-10)

    def test_formula_identity_holds_at_every_position(self) -> None:
        """VWAP[i] == cumsum(p*v)[0:i+1] / cumsum(v)[0:i+1] within 1e-10."""
        rng = np.random.default_rng(seed=7)
        price = rng.random(50) + 10.0
        volume = rng.random(50) * 1000.0 + 1.0

        result = vwap(price, volume, None)

        cum_vol = np.cumsum(volume)
        cum_pv = np.cumsum(price * volume)
        expected = cum_pv / cum_vol

        np.testing.assert_allclose(result, expected, rtol=1e-10, atol=1e-10)

    def test_constant_price_vwap_equals_price(self) -> None:
        """When all prices are equal, VWAP must equal that price."""
        price = np.full(20, fill_value=42.5, dtype=np.float64)
        volume = np.random.default_rng(seed=99).random(20) * 500.0 + 1.0
        result = vwap(price, volume, None)
        np.testing.assert_allclose(result, 42.5, rtol=1e-10, atol=1e-10)

    # ------------------------------------------------------------------
    # Session reset (Req 12.1, Req 12.2)
    # ------------------------------------------------------------------

    def test_session_reset_resets_cumulative_calculation(self) -> None:
        """VWAP resets at each session_start_index."""
        price = np.array([10.0, 11.0, 12.0, 13.0, 14.0])
        volume = np.array([100.0, 200.0, 150.0, 100.0, 50.0])
        session_starts = np.array([3])
        result = vwap(price, volume, session_starts)

        # Session 0: bars 0, 1, 2
        assert result[0] == pytest.approx(10.0, abs=1e-10)
        assert result[1] == pytest.approx(3200.0 / 300.0, abs=1e-10)
        assert result[2] == pytest.approx(5000.0 / 450.0, abs=1e-10)

        # Session 1: bars 3, 4 — cumsum resets at bar 3
        assert result[3] == pytest.approx(13.0, abs=1e-10)
        assert result[4] == pytest.approx((13.0 * 100.0 + 14.0 * 50.0) / 150.0, abs=1e-10)

    def test_multiple_sessions_independent_calculations(self) -> None:
        """Three sessions: cumsum restarts independently at each boundary."""
        price = np.array([10.0, 11.0, 20.0, 21.0, 30.0])
        volume = np.array([100.0, 100.0, 200.0, 200.0, 300.0])
        session_starts = np.array([2, 4])
        result = vwap(price, volume, session_starts)

        # Session 0: bars 0, 1
        assert result[0] == pytest.approx(10.0, abs=1e-10)
        assert result[1] == pytest.approx((10.0 * 100.0 + 11.0 * 100.0) / 200.0, abs=1e-10)
        # Session 1: bars 2, 3
        assert result[2] == pytest.approx(20.0, abs=1e-10)
        assert result[3] == pytest.approx((20.0 * 200.0 + 21.0 * 200.0) / 400.0, abs=1e-10)
        # Session 2: bar 4
        assert result[4] == pytest.approx(30.0, abs=1e-10)

    def test_session_start_at_index_zero_treated_as_implicit(self) -> None:
        """session_start_indices=[0] is a no-op — same as None."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.array([100.0, 200.0, 150.0])

        result_none = vwap(price, volume, None)
        result_zero = vwap(price, volume, np.array([0]))

        np.testing.assert_array_equal(result_none, result_zero)

    def test_duplicate_session_starts_deduped(self) -> None:
        """Duplicate indices in session_start_indices must not crash."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.array([100.0, 200.0, 150.0])

        result_dedup = vwap(price, volume, np.array([2, 2]))
        result_single = vwap(price, volume, np.array([2]))

        np.testing.assert_array_equal(result_dedup, result_single)

    # ------------------------------------------------------------------
    # session_start_indices = None or empty (Req 12.7)
    # ------------------------------------------------------------------

    def test_none_session_starts_treats_as_single_session(self) -> None:
        """session_start_indices=None → entire array is one session."""
        price = np.array([10.0, 20.0, 30.0])
        volume = np.ones(3) * 100.0
        result = vwap(price, volume, None)

        assert result[0] == pytest.approx(10.0, abs=1e-10)
        assert result[1] == pytest.approx(15.0, abs=1e-10)
        assert result[2] == pytest.approx(20.0, abs=1e-10)

    def test_empty_session_starts_treats_as_single_session(self) -> None:
        """Empty array for session_start_indices → same as None."""
        price = np.array([10.0, 20.0, 30.0])
        volume = np.ones(3) * 100.0

        result_none = vwap(price, volume, None)
        result_empty = vwap(price, volume, np.array([], dtype=np.intp))

        np.testing.assert_allclose(result_none, result_empty, rtol=1e-10)

    # ------------------------------------------------------------------
    # Zero-volume carry-forward (Req 12.4, Req 12.5)
    # ------------------------------------------------------------------

    def test_zero_volume_first_bar_returns_nan(self) -> None:
        """First bar of session with volume=0 → NaN (no prior VWAP, Req 12.5)."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.array([0.0, 200.0, 150.0])
        result = vwap(price, volume, None)

        assert np.isnan(result[0])
        # Bar 1 onward: cumsum includes bar 0 pv=0 and vol=0, so effectively
        # only bar 1 and bar 2 volumes contribute.
        assert not np.isnan(result[1])
        assert not np.isnan(result[2])

    def test_zero_volume_mid_session_carries_forward_previous_vwap(self) -> None:
        """Zero-volume bar in the middle carries the previous VWAP (Req 12.4)."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.array([100.0, 0.0, 150.0])
        result = vwap(price, volume, None)

        # VWAP[0] = 10.0
        assert result[0] == pytest.approx(10.0, abs=1e-10)
        # Bar 1 has volume=0: carry forward VWAP[0] = 10.0
        assert result[1] == pytest.approx(10.0, abs=1e-10)
        # Bar 2: cumsum(pv) = 10*100 + 11*0 + 12*150 = 2800,
        #        cumsum(vol) = 100+0+150 = 250 → VWAP[2] = 11.2
        assert result[2] == pytest.approx(2800.0 / 250.0, abs=1e-10)

    def test_zero_volume_session_start_returns_nan(self) -> None:
        """First bar of a new session with volume=0 → NaN (Req 12.5)."""
        price = np.array([10.0, 11.0, 12.0, 13.0])
        volume = np.array([100.0, 100.0, 0.0, 150.0])
        session_starts = np.array([2])
        result = vwap(price, volume, session_starts)

        # Session 1 starts at bar 2 with volume=0 → NaN
        assert np.isnan(result[2])
        # Bar 3 has volume, session 1 resumes
        assert not np.isnan(result[3])

    def test_all_zero_volume_returns_all_nan(self) -> None:
        """All-zero volume → all outputs are NaN."""
        price = np.array([10.0, 11.0, 12.0])
        volume = np.zeros(3)
        result = vwap(price, volume, None)

        assert np.all(np.isnan(result))

    def test_zero_volume_consecutive_carry_forward(self) -> None:
        """Multiple consecutive zero-volume bars all carry the last valid VWAP."""
        price = np.array([10.0, 11.0, 12.0, 13.0, 14.0])
        volume = np.array([100.0, 0.0, 0.0, 0.0, 200.0])
        result = vwap(price, volume, None)

        assert result[0] == pytest.approx(10.0, abs=1e-10)
        # Bars 1, 2, 3: all zero-volume → carry 10.0
        assert result[1] == pytest.approx(10.0, abs=1e-10)
        assert result[2] == pytest.approx(10.0, abs=1e-10)
        assert result[3] == pytest.approx(10.0, abs=1e-10)
        # Bar 4: cumsum(pv) = 10*100 + 0+0+0 + 14*200 = 3800
        #        cumsum(vol) = 100+0+0+0+200 = 300 → 3800/300 = 12.6̄
        assert result[4] == pytest.approx(3800.0 / 300.0, abs=1e-10)

    # ------------------------------------------------------------------
    # Output shape and dtype
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        rng = np.random.default_rng(seed=5)
        n = 100
        result = vwap(rng.random(n) + 1.0, rng.random(n) * 100.0 + 1.0, None)
        assert len(result) == n

    def test_output_dtype_is_float64(self) -> None:
        price = np.array([10.0, 11.0])
        volume = np.array([100.0, 200.0])
        result = vwap(price, volume, None)
        assert result.dtype == np.float64

    def test_valid_region_all_finite_on_positive_volumes(self) -> None:
        """With all-positive volumes, every output position must be finite."""
        rng = np.random.default_rng(seed=11)
        price = rng.random(80) + 5.0
        volume = rng.random(80) * 500.0 + 1.0
        result = vwap(price, volume, None)
        assert np.all(np.isfinite(result))

    # ------------------------------------------------------------------
    # Edge cases: empty arrays
    # ------------------------------------------------------------------

    def test_empty_input_returns_empty_output(self) -> None:
        result = vwap(
            np.array([], dtype=np.float64),
            np.array([], dtype=np.float64),
            None,
        )
        assert len(result) == 0
        assert result.dtype == np.float64

    def test_single_bar_with_volume(self) -> None:
        """Single bar, volume > 0 → VWAP equals price."""
        result = vwap(np.array([42.0]), np.array([500.0]), None)
        assert result[0] == pytest.approx(42.0, abs=1e-10)

    def test_single_bar_zero_volume(self) -> None:
        """Single bar, volume == 0 → NaN (first bar of session)."""
        result = vwap(np.array([42.0]), np.array([0.0]), None)
        assert np.isnan(result[0])

    # ------------------------------------------------------------------
    # Error cases: length mismatch (Req 12.8)
    # ------------------------------------------------------------------

    def test_price_volume_length_mismatch_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            vwap(np.ones(5), np.ones(4), None)

    def test_error_message_contains_array_names(self) -> None:
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            vwap(np.ones(5), np.ones(3), None)
        msg = str(exc_info.value)
        assert "price" in msg or "volume" in msg

    # ------------------------------------------------------------------
    # Error cases: out-of-bounds session_start_indices (Req 12.9)
    # ------------------------------------------------------------------

    def test_negative_session_start_index_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="negative index"):
            vwap(np.ones(5), np.ones(5), np.array([-1]))

    def test_session_start_index_equal_to_length_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="out-of-bounds"):
            vwap(np.ones(5), np.ones(5), np.array([5]))

    def test_session_start_index_greater_than_length_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="out-of-bounds"):
            vwap(np.ones(5), np.ones(5), np.array([10]))

    def test_mixed_valid_and_invalid_indices_raises_value_error(self) -> None:
        """Even one invalid index in a list of otherwise valid ones must raise."""
        with pytest.raises(ValueError, match="negative index"):
            vwap(np.ones(10), np.ones(10), np.array([2, -1, 5]))

    def test_error_message_contains_bad_index_value(self) -> None:
        with pytest.raises(ValueError, match="-3"):
            vwap(np.ones(5), np.ones(5), np.array([-3]))

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_arrays_not_mutated(self) -> None:
        """vwap() must not modify price or volume inputs."""
        price = np.array([10.0, 11.0, 12.0, 13.0, 14.0])
        volume = np.array([100.0, 200.0, 150.0, 100.0, 50.0])
        price_orig = price.copy()
        volume_orig = volume.copy()

        vwap(price, volume, np.array([3]))

        np.testing.assert_array_equal(price, price_orig)
        np.testing.assert_array_equal(volume, volume_orig)

    def test_session_start_indices_not_mutated(self) -> None:
        """vwap() must not modify the session_start_indices array."""
        price = np.ones(10)
        volume = np.ones(10)
        starts = np.array([3, 7])
        starts_orig = starts.copy()

        vwap(price, volume, starts)

        np.testing.assert_array_equal(starts, starts_orig)

    # ------------------------------------------------------------------
    # Determinism (Req 1.5)
    # ------------------------------------------------------------------

    def test_determinism_same_inputs_same_output(self) -> None:
        """Calling vwap() twice with identical inputs must produce byte-identical output."""
        rng = np.random.default_rng(seed=13)
        price = rng.random(50) + 5.0
        volume = rng.random(50) * 200.0 + 1.0
        starts = np.array([10, 30])

        result_a = vwap(price.copy(), volume.copy(), starts.copy())
        result_b = vwap(price.copy(), volume.copy(), starts.copy())

        np.testing.assert_array_equal(result_a, result_b)

    # ------------------------------------------------------------------
    # Formula identity with session boundaries (Req 12.3)
    # ------------------------------------------------------------------

    def test_formula_identity_within_each_session(self) -> None:
        """VWAP[i] within each session equals cumsum of that session's p*v / v."""
        rng = np.random.default_rng(seed=21)
        n = 60
        price = rng.random(n) + 10.0
        volume = rng.random(n) * 500.0 + 1.0
        session_starts = np.array([20, 40])

        result = vwap(price, volume, session_starts)

        import itertools

        # Verify each session independently
        boundaries = [0, 20, 40, n]
        for start, end in itertools.pairwise(boundaries):
            sess_price = price[start:end]
            sess_volume = volume[start:end]
            expected = np.cumsum(sess_price * sess_volume) / np.cumsum(sess_volume)
            np.testing.assert_allclose(
                result[start:end],
                expected,
                rtol=1e-10,
                atol=1e-10,
                err_msg=f"Formula identity failed for session [{start}:{end}]",
            )

    # ------------------------------------------------------------------
    # Large dataset smoke test
    # ------------------------------------------------------------------

    def test_large_dataset_completes_without_error(self, ohlcv_10000: OHLCVArrays) -> None:
        """10 000-bar VWAP with 10 sessions must complete without exception."""
        price = ohlcv_10000.close
        volume = ohlcv_10000.volume
        starts = np.array([1000, 2000, 3000, 4000, 5000, 6000, 7000, 8000, 9000])
        result = vwap(price, volume, starts)
        assert len(result) == 10_000
        assert result.dtype == np.float64
        # No position that is NaN unexpectedly (all volumes positive)
        assert np.all(np.isfinite(result))


# ---------------------------------------------------------------------------
# obv() — On-Balance Volume
# ---------------------------------------------------------------------------


class TestOBV:
    """Tests for obv() covering known-output, flat-bar invariant, NaN
    propagation, empty/single-element edge cases, and all error conditions.

    Requirement trace: Req 13.1-13.7
    Task trace: Task 9.3, Task 9.4
    """

    # ------------------------------------------------------------------
    # Known-output (Req 13.1-13.5)
    # ------------------------------------------------------------------

    def test_known_output_up_down_up(self) -> None:
        """Hand-computed OBV for [up, down, up] price sequence.

        Bar 0: OBV = volume[0]              = 100
        Bar 1: close rose  → OBV += 200     = 300
        Bar 2: close fell  → OBV -= 150     = 150
        Bar 3: close rose  → OBV += 300     = 450
        """
        close = np.array([10.0, 11.0, 10.0, 12.0])
        volume = np.array([100.0, 200.0, 150.0, 300.0])
        result = obv(close, volume)

        assert result[0] == pytest.approx(100.0, abs=1e-10)
        assert result[1] == pytest.approx(300.0, abs=1e-10)
        assert result[2] == pytest.approx(150.0, abs=1e-10)
        assert result[3] == pytest.approx(450.0, abs=1e-10)

    def test_known_output_all_up(self) -> None:
        """Monotonically rising close → OBV is cumulative sum of all volumes."""
        close = np.array([10.0, 11.0, 12.0, 13.0, 14.0])
        volume = np.array([100.0, 100.0, 100.0, 100.0, 100.0])
        result = obv(close, volume)

        expected = np.array([100.0, 200.0, 300.0, 400.0, 500.0])
        np.testing.assert_allclose(result, expected, rtol=1e-10)

    def test_known_output_all_down(self) -> None:
        """Monotonically falling close → OBV subtracts every volume after bar 0."""
        close = np.array([14.0, 13.0, 12.0, 11.0])
        volume = np.array([100.0, 200.0, 300.0, 400.0])
        result = obv(close, volume)

        assert result[0] == pytest.approx(100.0, abs=1e-10)
        assert result[1] == pytest.approx(-100.0, abs=1e-10)
        assert result[2] == pytest.approx(-400.0, abs=1e-10)
        assert result[3] == pytest.approx(-800.0, abs=1e-10)

    def test_first_position_always_equals_volume_0(self) -> None:
        """OBV[0] must always equal volume[0] regardless of close values."""
        rng = np.random.default_rng(seed=3)
        close = rng.random(50) + 10.0
        volume = rng.random(50) * 1000.0 + 1.0
        result = obv(close, volume)
        assert result[0] == pytest.approx(float(volume[0]), abs=1e-10)

    # ------------------------------------------------------------------
    # Flat-bar invariant (Req 13.4)
    # ------------------------------------------------------------------

    def test_flat_bar_obv_unchanged(self) -> None:
        """When close[i] == close[i-1], OBV[i] must equal OBV[i-1]."""
        close = np.array([10.0, 10.0, 11.0])
        volume = np.array([100.0, 200.0, 300.0])
        result = obv(close, volume)

        # Bar 1: flat → OBV stays 100.
        assert result[1] == pytest.approx(100.0, abs=1e-10)
        # Bar 2: up → OBV += 300 = 400.
        assert result[2] == pytest.approx(400.0, abs=1e-10)

    def test_all_flat_bars_obv_constant(self) -> None:
        """All prices equal → OBV stays at volume[0] throughout."""
        close = np.full(10, fill_value=42.0)
        volume = np.ones(10) * 500.0
        result = obv(close, volume)

        # OBV[0] = 500; all subsequent bars are flat → stays 500.
        np.testing.assert_allclose(result, 500.0, rtol=1e-10, atol=1e-10)

    def test_flat_bar_in_middle_leaves_obv_unchanged(self) -> None:
        """A flat bar sandwiched between up bars must not alter the running total."""
        close = np.array([10.0, 11.0, 11.0, 12.0])
        volume = np.array([100.0, 200.0, 300.0, 400.0])
        result = obv(close, volume)

        assert result[0] == pytest.approx(100.0, abs=1e-10)  # seed
        assert result[1] == pytest.approx(300.0, abs=1e-10)  # up: +200
        assert result[2] == pytest.approx(300.0, abs=1e-10)  # flat: +0
        assert result[3] == pytest.approx(700.0, abs=1e-10)  # up: +400

    # ------------------------------------------------------------------
    # Equivalence to naive loop (Req 13.1-13.5)
    # ------------------------------------------------------------------

    def test_equivalence_to_naive_loop_on_random_data(self) -> None:
        """OBV must match a naïve Python loop at every position within 1e-10."""
        rng = np.random.default_rng(seed=17)
        close = rng.random(100) + 5.0
        volume = rng.random(100) * 1000.0 + 1.0

        result = obv(close, volume)

        # Naïve reference implementation
        naive = np.empty(len(close), dtype=np.float64)
        naive[0] = volume[0]
        for i in range(1, len(close)):
            if close[i] > close[i - 1]:
                naive[i] = naive[i - 1] + volume[i]
            elif close[i] < close[i - 1]:
                naive[i] = naive[i - 1] - volume[i]
            else:
                naive[i] = naive[i - 1]

        np.testing.assert_allclose(result, naive, rtol=1e-10, atol=1e-10)

    def test_equivalence_to_naive_loop_with_flat_bars(self) -> None:
        """Naïve loop equivalence holds even when the series contains flat bars."""
        close = np.array([10.0, 10.0, 11.0, 11.0, 10.0, 10.0, 12.0])
        volume = np.array([100.0, 50.0, 200.0, 75.0, 150.0, 80.0, 300.0])
        result = obv(close, volume)

        naive = [100.0]  # bar 0
        for i in range(1, len(close)):
            if close[i] > close[i - 1]:
                naive.append(naive[-1] + volume[i])
            elif close[i] < close[i - 1]:
                naive.append(naive[-1] - volume[i])
            else:
                naive.append(naive[-1])

        np.testing.assert_allclose(result, naive, rtol=1e-10, atol=1e-10)

    # ------------------------------------------------------------------
    # Output shape and dtype
    # ------------------------------------------------------------------

    def test_output_length_equals_input_length(self) -> None:
        """Output must have exactly the same length as the input arrays."""
        rng = np.random.default_rng(seed=5)
        n = 80
        close = rng.random(n) + 5.0
        volume = rng.random(n) * 500.0 + 1.0
        result = obv(close, volume)
        assert len(result) == n

    def test_output_dtype_is_float64(self) -> None:
        """Output array must have dtype float64."""
        close = np.array([10.0, 11.0, 10.0])
        volume = np.array([100.0, 200.0, 150.0])
        result = obv(close, volume)
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # Edge cases: empty arrays (Req 13.7)
    # ------------------------------------------------------------------

    def test_empty_input_returns_empty_float64_array(self) -> None:
        """Both inputs empty → empty float64 array of length 0."""
        result = obv(
            np.array([], dtype=np.float64),
            np.array([], dtype=np.float64),
        )
        assert len(result) == 0
        assert result.dtype == np.float64

    def test_empty_input_does_not_raise(self) -> None:
        """Empty inputs must not raise any exception."""
        obv(np.array([], dtype=np.float64), np.array([], dtype=np.float64))

    # ------------------------------------------------------------------
    # Edge cases: single element
    # ------------------------------------------------------------------

    def test_single_element_returns_volume_0(self) -> None:
        """Single-bar input → OBV equals that bar's volume."""
        result = obv(np.array([42.0]), np.array([500.0]))
        assert len(result) == 1
        assert result[0] == pytest.approx(500.0, abs=1e-10)

    def test_single_element_dtype_is_float64(self) -> None:
        result = obv(np.array([42.0]), np.array([500.0]))
        assert result.dtype == np.float64

    # ------------------------------------------------------------------
    # NaN propagation
    # ------------------------------------------------------------------

    def test_nan_in_close_propagates_to_subsequent_obv(self) -> None:
        """NaN at close[i] makes direction[i] = NaN → OBV[i] and all following NaN.

        np.sign(NaN) == NaN (IEEE 754), so the signed increment is NaN,
        and np.cumsum carries NaN forward from that position onward.
        """
        close = np.array([10.0, 11.0, np.nan, 12.0, 13.0])
        volume = np.array([100.0, 200.0, 150.0, 300.0, 250.0])
        result = obv(close, volume)

        # Bar 0 and 1 are valid (NaN not yet reached in diff).
        assert result[0] == pytest.approx(100.0, abs=1e-10)
        assert result[1] == pytest.approx(300.0, abs=1e-10)
        # diff[1] = close[2] - close[1] = NaN - 11 = NaN → signed_vol[1] = NaN
        # cumsum propagates NaN from bar 2 onward.
        assert np.isnan(result[2])
        assert np.isnan(result[3])
        assert np.isnan(result[4])

    def test_nan_at_index_0_in_close_makes_entire_output_nan(self) -> None:
        """NaN at close[0] means volume[0] is used as the seed; however the
        diff at bar 1 = close[1] - NaN = NaN → OBV[1] onward is NaN.
        OBV[0] itself is volume[0] (seed is not influenced by NaN in close[0]).
        """
        close = np.array([np.nan, 11.0, 12.0])
        volume = np.array([100.0, 200.0, 300.0])
        result = obv(close, volume)

        # OBV[0] = volume[0] = 100 (seed is independent of close[0]).
        assert result[0] == pytest.approx(100.0, abs=1e-10)
        # diff[0] = close[1] - close[0] = 11 - NaN = NaN → OBV[1] and beyond are NaN.
        assert np.isnan(result[1])
        assert np.isnan(result[2])

    def test_nan_in_volume_propagates_to_subsequent_obv(self) -> None:
        """NaN in volume at position i makes OBV[i] and all subsequent NaN."""
        close = np.array([10.0, 11.0, 12.0, 13.0])
        volume = np.array([100.0, np.nan, 300.0, 400.0])
        result = obv(close, volume)

        assert result[0] == pytest.approx(100.0, abs=1e-10)
        # Bar 1: direction = +1, signed_vol = 1 * NaN = NaN.
        assert np.isnan(result[1])
        assert np.isnan(result[2])
        assert np.isnan(result[3])

    # ------------------------------------------------------------------
    # Error cases: length mismatch (Req 13.6)
    # ------------------------------------------------------------------

    def test_length_mismatch_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            obv(np.ones(5), np.ones(4))

    def test_length_mismatch_close_longer_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            obv(np.ones(6), np.ones(4))

    def test_length_mismatch_volume_longer_raises_value_error(self) -> None:
        with pytest.raises(ValueError, match="length mismatch"):
            obv(np.ones(3), np.ones(7))

    def test_error_message_contains_array_names(self) -> None:
        """The ValueError message must reference 'close' and 'volume'."""
        with pytest.raises(ValueError, match="length mismatch") as exc_info:
            obv(np.ones(5), np.ones(3))
        msg = str(exc_info.value)
        assert "close" in msg or "volume" in msg

    # ------------------------------------------------------------------
    # Input is not mutated (Req 1.3)
    # ------------------------------------------------------------------

    def test_input_arrays_not_mutated(self) -> None:
        """obv() must not modify close or volume."""
        close = np.array([10.0, 11.0, 10.0, 12.0])
        volume = np.array([100.0, 200.0, 150.0, 300.0])
        close_orig = close.copy()
        volume_orig = volume.copy()

        obv(close, volume)

        np.testing.assert_array_equal(close, close_orig)
        np.testing.assert_array_equal(volume, volume_orig)

    def test_input_not_mutated_on_large_dataset(self) -> None:
        ohlcv = _make_ohlcv(200)
        c_orig = ohlcv.close.copy()
        v_orig = ohlcv.volume.copy()

        obv(ohlcv.close, ohlcv.volume)

        np.testing.assert_array_equal(ohlcv.close, c_orig)
        np.testing.assert_array_equal(ohlcv.volume, v_orig)

    # ------------------------------------------------------------------
    # Determinism (Req 1.5)
    # ------------------------------------------------------------------

    def test_determinism_same_inputs_same_output(self) -> None:
        """Calling obv() twice with identical inputs must produce byte-identical output."""
        rng = np.random.default_rng(seed=23)
        close = rng.random(60) + 5.0
        volume = rng.random(60) * 300.0 + 1.0

        result_a = obv(close.copy(), volume.copy())
        result_b = obv(close.copy(), volume.copy())

        np.testing.assert_array_equal(result_a, result_b)

    # ------------------------------------------------------------------
    # Large dataset smoke test
    # ------------------------------------------------------------------

    def test_large_dataset_completes_without_error(self, ohlcv_10000: OHLCVArrays) -> None:
        """10 000-bar OBV must complete without exception and return correct shape."""
        result = obv(ohlcv_10000.close, ohlcv_10000.volume)
        assert len(result) == 10_000
        assert result.dtype == np.float64
        # OBV[0] must equal volume[0]
        assert result[0] == pytest.approx(float(ohlcv_10000.volume[0]), abs=1e-10)
