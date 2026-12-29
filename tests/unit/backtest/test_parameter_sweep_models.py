"""Property tests for ParamRange and signal rule models.

Validates: Requirements 1.2, 1.3, 1.4, 1.5
Properties tested:
- Property 1: Range Generation Correctness
- Property 2: Invalid Range Rejection
- SignalRule JSON round-trip
- IndicatorDef field validation
"""

from __future__ import annotations

import math

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.parameter_sweep import (
    CrossAbove,
    CrossBelow,
    IndicatorDef,
    ParamRange,
    SignalRule,
    ThresholdAbove,
    ThresholdBelow,
    TimeInBars,
)


# ── Property 1: Range Generation Correctness ─────────────────────────────────


class TestParamRangeGeneration:
    """Property 1: generated values start at start, increment by step, all <= stop."""

    def test_single_value_when_step_zero(self) -> None:
        r = ParamRange(start=5.0, stop=5.0, step=0.0)
        assert r.generate_values() == [5.0]

    def test_single_value_arbitrary_start_step_zero(self) -> None:
        r = ParamRange(start=42.7, stop=42.7, step=0.0)
        assert r.generate_values() == [42.7]

    def test_basic_integer_range(self) -> None:
        r = ParamRange(start=1.0, stop=5.0, step=1.0)
        values = r.generate_values()
        assert values == [1.0, 2.0, 3.0, 4.0, 5.0]

    def test_fractional_step(self) -> None:
        r = ParamRange(start=0.0, stop=1.0, step=0.25)
        values = r.generate_values()
        assert len(values) == 5
        assert math.isclose(values[0], 0.0)
        assert math.isclose(values[-1], 1.0)

    def test_start_equals_stop_positive_step(self) -> None:
        r = ParamRange(start=3.0, stop=3.0, step=1.0)
        values = r.generate_values()
        assert values == [3.0]

    @given(
        start=st.floats(min_value=-1000.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
        step=st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False),
        n_steps=st.integers(min_value=0, max_value=50),
    )
    @settings(max_examples=200)
    def test_property_generated_values_within_bounds(self, start: float, step: float, n_steps: int) -> None:
        """All generated values are >= start and <= stop (within tolerance)."""
        stop = start + n_steps * step
        r = ParamRange(start=start, stop=stop, step=step)
        values = r.generate_values()

        assert len(values) >= 1
        assert math.isclose(values[0], start, rel_tol=1e-9, abs_tol=1e-12)
        for v in values:
            # Allow tiny floating-point overshoot
            assert v >= start - 1e-9
            assert v <= stop + 1e-9

    @given(
        start=st.floats(min_value=-100.0, max_value=100.0, allow_nan=False, allow_infinity=False),
        step=st.floats(min_value=0.1, max_value=10.0, allow_nan=False, allow_infinity=False),
        n_steps=st.integers(min_value=1, max_value=20),
    )
    @settings(max_examples=200)
    def test_property_values_increment_by_step(self, start: float, step: float, n_steps: int) -> None:
        """Consecutive values differ by exactly step (within floating-point tolerance)."""
        stop = start + n_steps * step
        r = ParamRange(start=start, stop=stop, step=step)
        values = r.generate_values()

        for i in range(1, len(values)):
            diff = values[i] - values[i - 1]
            assert math.isclose(diff, step, rel_tol=1e-9, abs_tol=1e-12)


# ── Property 2: Invalid Range Rejection ───────────────────────────────────────


class TestParamRangeInvalidRejection:
    """Property 2: (start > stop with step > 0) raises ValidationError."""

    def test_start_greater_than_stop_positive_step(self) -> None:
        with pytest.raises(ValidationError):
            ParamRange(start=10.0, stop=5.0, step=1.0)

    def test_negative_step_rejected(self) -> None:
        """Step < 0 is rejected by the ge=0.0 Field constraint."""
        with pytest.raises(ValidationError):
            ParamRange(start=1.0, stop=10.0, step=-1.0)

    @given(
        start=st.floats(min_value=1.0, max_value=1000.0, allow_nan=False, allow_infinity=False),
        offset=st.floats(min_value=0.01, max_value=500.0, allow_nan=False, allow_infinity=False),
        step=st.floats(min_value=0.01, max_value=100.0, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=200)
    def test_property_start_gt_stop_always_rejected(self, start: float, offset: float, step: float) -> None:
        """Any range with start > stop and step > 0 raises ValidationError."""
        stop = start - offset  # guaranteed start > stop
        with pytest.raises(ValidationError):
            ParamRange(start=start, stop=stop, step=step)


# ── SignalRule JSON Serialization Round-Trip ───────────────────────────────────


class TestSignalRuleRoundTrip:
    """Signal rules serialize to JSON and deserialize without loss."""

    def test_cross_above_round_trip(self) -> None:
        rule = CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma")
        json_str = rule.model_dump_json()
        restored = CrossAbove.model_validate_json(json_str)
        assert restored == rule
        assert restored.rule_type == "cross_above"

    def test_cross_below_round_trip(self) -> None:
        rule = CrossBelow(indicator_a="price", indicator_b="lower_band")
        json_str = rule.model_dump_json()
        restored = CrossBelow.model_validate_json(json_str)
        assert restored == rule
        assert restored.rule_type == "cross_below"

    def test_threshold_above_round_trip(self) -> None:
        rule = ThresholdAbove(indicator="rsi", threshold_param="rsi_overbought")
        json_str = rule.model_dump_json()
        restored = ThresholdAbove.model_validate_json(json_str)
        assert restored == rule
        assert restored.rule_type == "threshold_above"

    def test_threshold_below_round_trip(self) -> None:
        rule = ThresholdBelow(indicator="rsi", threshold_param="rsi_oversold")
        json_str = rule.model_dump_json()
        restored = ThresholdBelow.model_validate_json(json_str)
        assert restored == rule
        assert restored.rule_type == "threshold_below"

    def test_time_in_bars_round_trip(self) -> None:
        rule = TimeInBars(bar_count_param="hold_period")
        json_str = rule.model_dump_json()
        restored = TimeInBars.model_validate_json(json_str)
        assert restored == rule
        assert restored.rule_type == "time_in_bars"

    def test_base_signal_rule_round_trip(self) -> None:
        rule = SignalRule(rule_type="custom")
        json_str = rule.model_dump_json()
        restored = SignalRule.model_validate_json(json_str)
        assert restored == rule


# ── IndicatorDef Validation ───────────────────────────────────────────────────


class TestIndicatorDefValidation:
    """IndicatorDef field validation — empty func name, missing output_name, etc."""

    def test_valid_indicator_def(self) -> None:
        ind = IndicatorDef(func="sma", input_col="close", param_key="sma_period", output_name="fast_sma")
        assert ind.func == "sma"
        assert ind.input_col == "close"
        assert ind.param_key == "sma_period"
        assert ind.output_name == "fast_sma"
        assert ind.secondary_inputs == {}

    def test_with_secondary_inputs(self) -> None:
        ind = IndicatorDef(
            func="atr",
            input_col="close",
            param_key="atr_period",
            output_name="atr_val",
            secondary_inputs={"high": "high", "low": "low"},
        )
        assert ind.secondary_inputs == {"high": "high", "low": "low"}

    def test_empty_func_rejected(self) -> None:
        with pytest.raises(ValidationError):
            IndicatorDef(func="", input_col="close", param_key="p", output_name="x")

    def test_empty_input_col_rejected(self) -> None:
        with pytest.raises(ValidationError):
            IndicatorDef(func="sma", input_col="", param_key="p", output_name="x")

    def test_empty_param_key_accepted_for_non_parameterized(self) -> None:
        """Empty param_key is valid — indicates a non-parameterized indicator (e.g., VWAP)."""
        ind = IndicatorDef(func="vwap", input_col="close", param_key="", output_name="vwap_out")
        assert ind.param_key == ""

    def test_empty_output_name_rejected(self) -> None:
        with pytest.raises(ValidationError):
            IndicatorDef(func="sma", input_col="close", param_key="p", output_name="")

    def test_indicator_def_round_trip(self) -> None:
        ind = IndicatorDef(
            func="ema",
            input_col="close",
            param_key="ema_period",
            output_name="slow_ema",
            secondary_inputs={"volume": "volume"},
        )
        json_str = ind.model_dump_json()
        restored = IndicatorDef.model_validate_json(json_str)
        assert restored == ind

    def test_indicator_def_is_frozen(self) -> None:
        ind = IndicatorDef(func="sma", input_col="close", param_key="p", output_name="x")
        with pytest.raises(ValidationError):
            ind.func = "ema"  # type: ignore[misc]


# ── Immutability ──────────────────────────────────────────────────────────────


class TestModelImmutability:
    """All models are frozen — assignment raises ValidationError."""

    def test_param_range_frozen(self) -> None:
        r = ParamRange(start=1.0, stop=5.0, step=1.0)
        with pytest.raises(ValidationError):
            r.start = 2.0  # type: ignore[misc]

    def test_signal_rule_frozen(self) -> None:
        rule = CrossAbove(indicator_a="a", indicator_b="b")
        with pytest.raises(ValidationError):
            rule.indicator_a = "c"  # type: ignore[misc]
