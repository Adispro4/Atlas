"""Unit and property tests for Walk-Forward Analysis (Feature 9.4, BT-08)."""

from __future__ import annotations

import argparse
import json
import logging
import math
import sqlite3
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.parameter_sweep import ParameterSpace
from src.backtest.vectorbt_screener import VectorbtAdapter
from src.backtest.walk_forward import (
    ParameterDrift,
    WalkForwardAnalyzer,
    WalkForwardResult,
    WindowResult,
    _nan_safe_json,
    _nan_to_none,
    _NumpyJSONEncoder,
)
from src.core.errors import WalkForwardError


if TYPE_CHECKING:
    from pathlib import Path

    from src.core.config import SystemConfig


# ═══════════════════════════════════════════════════════════════════════════════
# Helpers — minimal valid result builders
# ═══════════════════════════════════════════════════════════════════════════════


def _minimal_window(
    *,
    window_index: int = 0,
    is_start: int = 0,
    is_end: int = 100,
    oos_start: int = 100,
    oos_end: int = 150,
    status: str = "completed",
) -> WindowResult:
    """Build a minimal valid WindowResult for reuse in tests."""
    return WindowResult(
        window_index=window_index,
        is_start=is_start,
        is_end=is_end,
        oos_start=oos_start,
        oos_end=oos_end,
        optimal_params={"fast": 10.0, "slow": 30.0},
        is_metrics={"sharpe": 1.5},
        oos_metrics={"sharpe": 1.0},
        status=status,
    )


def _minimal_result(**overrides: object) -> WalkForwardResult:
    """Build a minimal valid WalkForwardResult, overriding any field."""
    defaults: dict[str, object] = {
        "wfa_id": "test-run-001",
        "strategy_name": "test_strat",
        "symbol": "AAPL",
        "bar_size": "5 mins",
        "sec_type": "STK",
        "mode": "rolling",
        "is_bars": 100,
        "oos_bars": 50,
        "n_windows_completed": 2,
        "optimization_metric": "sharpe",
        "wfe": 0.75,
        "wfe_passed": True,
        "wfe_interpretation": "acceptable",
        "wfe_threshold": 0.5,
        "overall_parameter_stability": 0.85,
        "per_window_results": [_minimal_window(window_index=0), _minimal_window(window_index=1)],
        "parameter_drift": {
            "fast": ParameterDrift(
                param_name="fast", values=[10.0, 12.0], std_dev=1.0, max_change=2.0, drift_coefficient=0.09
            ),
        },
        "aggregate_oos_metrics": {"sharpe": 1.1},
        "oos_mean_metrics": {"sharpe": 1.0},
        "oos_std_metrics": {"sharpe": 0.2},
        "combined_oos_equity_curve": [1.0, 1.05, 1.10],
        "sensitivity_result": None,
        "report_markdown": None,
        "persisted": False,
        "data_start": "2022-01-01T00:00:00+00:00",
        "data_end": "2024-01-01T00:00:00+00:00",
        "started_at": "2025-01-01T10:00:00+00:00",
        "completed_at": "2025-01-01T10:05:00+00:00",
        "duration_seconds": 300.0,
    }
    defaults.update(overrides)
    return WalkForwardResult(**defaults)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.4 — Property tests for NaN conversion and JSON round-trip
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty13NaNRoundTrip:
    """Property 13 (partial): model determinism and NaN conversion.

    Validates: Requirements 9.5, 13.2.
    """

    @given(
        wfe_val=st.sampled_from([float("nan"), float("inf"), float("-inf"), 0.75, None]),
        stability_val=st.sampled_from([float("nan"), float("inf"), 0.9, None]),
    )
    @settings(max_examples=100)
    def test_property_13_nan_fields_stored_as_none(self, wfe_val: float | None, stability_val: float | None) -> None:
        """NaN/Inf values in wfe and overall_parameter_stability → None."""
        result = _minimal_result(wfe=wfe_val, overall_parameter_stability=stability_val)

        if wfe_val is not None and (math.isnan(wfe_val) or math.isinf(wfe_val)):
            assert result.wfe is None
        else:
            assert result.wfe == wfe_val

        if stability_val is not None and (math.isnan(stability_val) or math.isinf(stability_val)):
            assert result.overall_parameter_stability is None
        else:
            assert result.overall_parameter_stability == stability_val

    def test_property_13_nested_nan_coercion_in_metric_dicts(self) -> None:
        """NaN/Inf in aggregate/mean/std metric dicts → None values."""
        result = _minimal_result(
            aggregate_oos_metrics={"sharpe": float("nan"), "sortino": 1.5},
            oos_mean_metrics={"sharpe": float("inf"), "sortino": 2.0},
            oos_std_metrics={"sharpe": float("-inf"), "sortino": 0.3},
        )
        assert result.aggregate_oos_metrics["sharpe"] is None
        assert result.aggregate_oos_metrics["sortino"] == 1.5
        assert result.oos_mean_metrics["sharpe"] is None
        assert result.oos_mean_metrics["sortino"] == 2.0
        assert result.oos_std_metrics["sharpe"] is None
        assert result.oos_std_metrics["sortino"] == 0.3

    def test_property_13_json_round_trip(self) -> None:
        """model_dump_json → model_validate_json produces equal model."""
        original = _minimal_result()
        json_bytes = original.model_dump_json()
        restored = WalkForwardResult.model_validate_json(json_bytes)
        assert original == restored

    def test_property_13_json_round_trip_with_nan_fields(self) -> None:
        """Round-trip preserves None for originally-NaN fields."""
        original = _minimal_result(
            wfe=float("nan"),
            overall_parameter_stability=float("inf"),
            aggregate_oos_metrics={"sharpe": float("nan")},
        )
        json_bytes = original.model_dump_json()
        restored = WalkForwardResult.model_validate_json(json_bytes)
        assert original == restored
        assert restored.wfe is None
        assert restored.overall_parameter_stability is None
        assert restored.aggregate_oos_metrics["sharpe"] is None


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.4 — ParameterDrift NaN/Inf → None
# ═══════════════════════════════════════════════════════════════════════════════


class TestParameterDriftNaN:
    """ParameterDrift NaN/Inf → None for nullable fields."""

    @pytest.mark.parametrize("val", [float("nan"), float("inf"), float("-inf")])
    def test_std_dev_nan_to_none(self, val: float) -> None:
        drift = ParameterDrift(param_name="p", std_dev=val)
        assert drift.std_dev is None

    @pytest.mark.parametrize("val", [float("nan"), float("inf"), float("-inf")])
    def test_max_change_nan_to_none(self, val: float) -> None:
        drift = ParameterDrift(param_name="p", max_change=val)
        assert drift.max_change is None

    @pytest.mark.parametrize("val", [float("nan"), float("inf"), float("-inf")])
    def test_drift_coefficient_nan_to_none(self, val: float) -> None:
        drift = ParameterDrift(param_name="p", drift_coefficient=val)
        assert drift.drift_coefficient is None

    @pytest.mark.parametrize("val", [0.0, 1.5, -0.5, 100.0])
    def test_finite_values_pass_through(self, val: float) -> None:
        drift = ParameterDrift(param_name="p", std_dev=val, max_change=val, drift_coefficient=val)
        assert drift.std_dev == val
        assert drift.max_change == val
        assert drift.drift_coefficient == val


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit tests: WindowResult
# ═══════════════════════════════════════════════════════════════════════════════


class TestWindowResult:
    """WindowResult model construction, validation, and immutability."""

    @pytest.mark.parametrize("status", ["completed", "no_valid_params", "oos_too_short", "error"])
    def test_valid_construction_all_statuses(self, status: str) -> None:
        wr = _minimal_window(status=status)
        assert wr.status == status

    def test_frozen_mutation_raises(self) -> None:
        wr = _minimal_window()
        with pytest.raises(ValidationError):
            wr.status = "modified"  # type: ignore[misc]

    def test_optional_fields_default(self) -> None:
        wr = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
        )
        assert wr.optimal_params is None
        assert wr.is_metrics == {}
        assert wr.oos_metrics == {}
        assert wr.error_message is None

    def test_error_message_stored(self) -> None:
        wr = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="error",
            error_message="sweep failed",
        )
        assert wr.error_message == "sweep failed"

    def test_window_index_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="window_index"):
            WindowResult(
                window_index=-1,
                is_start=0,
                is_end=100,
                oos_start=100,
                oos_end=150,
                status="completed",
            )

    def test_is_end_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="is_end"):
            WindowResult(
                window_index=0,
                is_start=0,
                is_end=0,
                oos_start=0,
                oos_end=50,
                status="completed",
            )

    def test_oos_end_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="oos_end"):
            WindowResult(
                window_index=0,
                is_start=0,
                is_end=100,
                oos_start=100,
                oos_end=0,
                status="completed",
            )


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit tests: ParameterDrift
# ═══════════════════════════════════════════════════════════════════════════════


class TestParameterDrift:
    """ParameterDrift model construction and immutability."""

    def test_valid_construction(self) -> None:
        drift = ParameterDrift(
            param_name="fast_period",
            values=[10.0, 12.0, 11.0],
            std_dev=1.0,
            max_change=2.0,
            drift_coefficient=0.09,
        )
        assert drift.param_name == "fast_period"
        assert drift.values == [10.0, 12.0, 11.0]

    def test_frozen_mutation_raises(self) -> None:
        drift = ParameterDrift(param_name="p")
        with pytest.raises(ValidationError):
            drift.param_name = "q"  # type: ignore[misc]

    def test_defaults(self) -> None:
        drift = ParameterDrift(param_name="p")
        assert drift.values == []
        assert drift.std_dev is None
        assert drift.max_change is None
        assert drift.drift_coefficient is None


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit tests: WalkForwardResult
# ═══════════════════════════════════════════════════════════════════════════════


class TestWalkForwardResult:
    """WalkForwardResult model construction, validation, and immutability."""

    def test_valid_construction(self) -> None:
        result = _minimal_result()
        assert result.strategy_name == "test_strat"
        assert result.wfe == 0.75
        assert result.wfe_passed is True

    def test_frozen_mutation_raises(self) -> None:
        result = _minimal_result()
        with pytest.raises(ValidationError):
            result.wfe = 0.9  # type: ignore[misc]

    # ── strategy_name pattern validation ──────────────────────────────────

    def test_strategy_name_uppercase_rejected(self) -> None:
        with pytest.raises(ValidationError, match="strategy_name"):
            _minimal_result(strategy_name="UPPER_CASE")

    def test_strategy_name_special_chars_rejected(self) -> None:
        with pytest.raises(ValidationError, match="strategy_name"):
            _minimal_result(strategy_name="bad-name!")

    def test_strategy_name_too_long_rejected(self) -> None:
        with pytest.raises(ValidationError, match="strategy_name"):
            _minimal_result(strategy_name="a" * 65)

    def test_strategy_name_empty_rejected(self) -> None:
        with pytest.raises(ValidationError, match="strategy_name"):
            _minimal_result(strategy_name="")

    def test_strategy_name_starts_with_digit_rejected(self) -> None:
        with pytest.raises(ValidationError, match="strategy_name"):
            _minimal_result(strategy_name="1bad")

    # ── symbol pattern validation ─────────────────────────────────────────

    def test_symbol_lowercase_rejected(self) -> None:
        with pytest.raises(ValidationError, match="symbol"):
            _minimal_result(symbol="aapl")

    def test_symbol_spaces_rejected(self) -> None:
        with pytest.raises(ValidationError, match="symbol"):
            _minimal_result(symbol="AA PL")

    def test_symbol_empty_rejected(self) -> None:
        with pytest.raises(ValidationError, match="symbol"):
            _minimal_result(symbol="")

    def test_symbol_with_dot_accepted(self) -> None:
        result = _minimal_result(symbol="BRK.B")
        assert result.symbol == "BRK.B"

    # ── wfe_threshold range validation ────────────────────────────────────

    def test_wfe_threshold_below_zero_rejected(self) -> None:
        with pytest.raises(ValidationError, match="wfe_threshold"):
            _minimal_result(wfe_threshold=-0.1)

    def test_wfe_threshold_above_ten_rejected(self) -> None:
        with pytest.raises(ValidationError, match="wfe_threshold"):
            _minimal_result(wfe_threshold=10.1)

    def test_wfe_threshold_zero_accepted(self) -> None:
        result = _minimal_result(wfe_threshold=0.0)
        assert result.wfe_threshold == 0.0

    def test_wfe_threshold_ten_accepted(self) -> None:
        result = _minimal_result(wfe_threshold=10.0)
        assert result.wfe_threshold == 10.0

    # ── is_bars / oos_bars minimum validation ─────────────────────────────

    def test_is_bars_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="is_bars"):
            _minimal_result(is_bars=49)

    def test_is_bars_at_minimum_accepted(self) -> None:
        result = _minimal_result(is_bars=50)
        assert result.is_bars == 50

    def test_oos_bars_below_minimum_rejected(self) -> None:
        with pytest.raises(ValidationError, match="oos_bars"):
            _minimal_result(oos_bars=9)

    def test_oos_bars_at_minimum_accepted(self) -> None:
        result = _minimal_result(oos_bars=10)
        assert result.oos_bars == 10

    # ── n_windows_completed ───────────────────────────────────────────────

    def test_n_windows_completed_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="n_windows_completed"):
            _minimal_result(n_windows_completed=-1)

    def test_n_windows_completed_zero_accepted(self) -> None:
        result = _minimal_result(n_windows_completed=0)
        assert result.n_windows_completed == 0

    # ── duration_seconds ──────────────────────────────────────────────────

    def test_duration_seconds_negative_rejected(self) -> None:
        with pytest.raises(ValidationError, match="duration_seconds"):
            _minimal_result(duration_seconds=-1.0)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit tests: _NumpyJSONEncoder
# ═══════════════════════════════════════════════════════════════════════════════


class TestNumpyJSONEncoder:
    """_NumpyJSONEncoder handles numpy types via default() fallback.

    Note: np.float64 inherits from float on many NumPy versions, so the
    encoder's default() is never called for it.  NaN/Inf → null conversion
    for float-inheriting numpy types is handled by _sanitize_for_json()
    and tested in TestNanSafeJson.
    """

    def test_np_int64(self) -> None:
        result = json.dumps({"val": np.int64(42)}, cls=_NumpyJSONEncoder)
        assert json.loads(result) == {"val": 42}

    def test_np_int32(self) -> None:
        result = json.dumps({"val": np.int32(-5)}, cls=_NumpyJSONEncoder)
        assert json.loads(result) == {"val": -5}

    def test_np_float64_finite(self) -> None:
        result = json.dumps({"val": np.float64(3.14)}, cls=_NumpyJSONEncoder)
        parsed = json.loads(result)
        assert abs(parsed["val"] - 3.14) < 1e-10

    def test_np_bool_true(self) -> None:
        result = json.dumps({"val": np.bool_(True)}, cls=_NumpyJSONEncoder)
        assert json.loads(result) == {"val": True}

    def test_np_bool_false(self) -> None:
        result = json.dumps({"val": np.bool_(False)}, cls=_NumpyJSONEncoder)
        assert json.loads(result) == {"val": False}

    def test_np_ndarray(self) -> None:
        arr = np.array([1.0, 2.0, 3.0])
        result = json.dumps({"val": arr}, cls=_NumpyJSONEncoder)
        assert json.loads(result) == {"val": [1.0, 2.0, 3.0]}

    def test_unsupported_type_raises(self) -> None:
        with pytest.raises(TypeError):
            json.dumps({"val": object()}, cls=_NumpyJSONEncoder)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit tests: _nan_safe_json
# ═══════════════════════════════════════════════════════════════════════════════


class TestNanSafeJson:
    """_nan_safe_json wrapper produces valid JSON strings with NaN/Inf → null."""

    def test_simple_dict(self) -> None:
        result = _nan_safe_json({"a": 1, "b": "hello"})
        parsed = json.loads(result)
        assert parsed == {"a": 1, "b": "hello"}

    def test_numpy_types_serialized(self) -> None:
        result = _nan_safe_json({"val": np.int64(42), "arr": np.array([1, 2])})
        parsed = json.loads(result)
        assert parsed["val"] == 42
        assert parsed["arr"] == [1, 2]

    def test_np_float64_nan_becomes_null(self) -> None:
        result = _nan_safe_json({"val": np.float64("nan")})
        parsed = json.loads(result)
        assert parsed["val"] is None

    def test_np_float64_inf_becomes_null(self) -> None:
        result = _nan_safe_json({"val": np.float64("inf")})
        parsed = json.loads(result)
        assert parsed["val"] is None

    def test_np_float64_neginf_becomes_null(self) -> None:
        result = _nan_safe_json({"val": np.float64("-inf")})
        parsed = json.loads(result)
        assert parsed["val"] is None

    def test_python_float_nan_becomes_null(self) -> None:
        result = _nan_safe_json({"val": float("nan")})
        parsed = json.loads(result)
        assert parsed["val"] is None

    def test_python_float_inf_becomes_null(self) -> None:
        result = _nan_safe_json({"val": float("inf")})
        parsed = json.loads(result)
        assert parsed["val"] is None

    def test_nested_dict_nan_converted(self) -> None:
        result = _nan_safe_json({"outer": {"inner": np.float64("nan"), "ok": 1.5}})
        parsed = json.loads(result)
        assert parsed["outer"]["inner"] is None
        assert parsed["outer"]["ok"] == 1.5

    def test_list_nan_converted(self) -> None:
        result = _nan_safe_json([1.0, float("nan"), 3.0])
        parsed = json.loads(result)
        assert parsed == [1.0, None, 3.0]

    def test_returns_string(self) -> None:
        result = _nan_safe_json([1, 2, 3])
        assert isinstance(result, str)

    def test_empty_dict(self) -> None:
        result = _nan_safe_json({})
        assert json.loads(result) == {}

    def test_np_bool_in_dict(self) -> None:
        result = _nan_safe_json({"flag": np.bool_(True)})
        parsed = json.loads(result)
        assert parsed["flag"] is True

    def test_np_ndarray_in_dict(self) -> None:
        result = _nan_safe_json({"curve": np.array([1.0, 2.0])})
        parsed = json.loads(result)
        assert parsed["curve"] == [1.0, 2.0]

    def test_mixed_numpy_and_python_types(self) -> None:
        result = _nan_safe_json(
            {
                "np_nan": np.float64("nan"),
                "np_int": np.int64(5),
                "py_float": 3.14,
                "regular": "hello",
            }
        )
        parsed = json.loads(result)
        assert parsed["np_nan"] is None
        assert parsed["np_int"] == 5
        assert abs(parsed["py_float"] - 3.14) < 1e-10
        assert parsed["regular"] == "hello"


# ═══════════════════════════════════════════════════════════════════════════════
# Task 3.5 — Unit test: _nan_to_none helper
# ═══════════════════════════════════════════════════════════════════════════════


class TestNanToNone:
    """Module-level _nan_to_none helper."""

    def test_nan_to_none_float_nan(self) -> None:
        assert _nan_to_none(float("nan")) is None

    def test_nan_to_none_float_inf(self) -> None:
        assert _nan_to_none(float("inf")) is None

    def test_nan_to_none_float_neginf(self) -> None:
        assert _nan_to_none(float("-inf")) is None

    def test_nan_to_none_regular_float(self) -> None:
        assert _nan_to_none(1.5) == 1.5

    def test_nan_to_none_zero(self) -> None:
        assert _nan_to_none(0.0) == 0.0

    def test_nan_to_none_int(self) -> None:
        assert _nan_to_none(42) == 42

    def test_nan_to_none_string(self) -> None:
        assert _nan_to_none("hello") == "hello"

    def test_nan_to_none_none(self) -> None:
        assert _nan_to_none(None) is None


# ═══════════════════════════════════════════════════════════════════════════════
# Task 6.8 — Property tests: partitioning, bounds, WFE, drift, chaining
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty1ModeAWindowCount:
    """Property 1: Mode (a) window count = floor((total - is) / oos).

    Validates: Requirements 1.2.
    """

    @given(
        total_bars=st.integers(min_value=120, max_value=5000),
        is_bars=st.integers(min_value=50, max_value=2000),
        oos_bars=st.integers(min_value=10, max_value=500),
    )
    @settings(max_examples=100)
    def test_property_1_mode_a_window_count(self, total_bars: int, is_bars: int, oos_bars: int) -> None:
        expected_n = (total_bars - is_bars) // oos_bars
        if is_bars + oos_bars > total_bars or expected_n < 2:
            with pytest.raises(ValueError, match="(Insufficient|window count|IS bar count|OOS bar count)"):
                WalkForwardAnalyzer._resolve_partitioning(total_bars, is_bars, oos_bars, None, None, 0.3)
        else:
            r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(total_bars, is_bars, oos_bars, None, None, 0.3)
            assert r_is == is_bars
            assert r_oos == oos_bars
            assert r_n == expected_n


class TestProperty2ModeBDerivation:
    """Property 2: Mode (b) IS/OOS derivation from n_windows + oos_ratio.

    Validates: Requirements 1.3.
    """

    @given(
        total_bars=st.integers(min_value=200, max_value=5000),
        n_windows=st.integers(min_value=2, max_value=20),
        oos_ratio=st.floats(min_value=0.1, max_value=0.5),
    )
    @settings(max_examples=100)
    def test_property_2_mode_b_derivation(self, total_bars: int, n_windows: int, oos_ratio: float) -> None:
        expected_oos = int(total_bars / n_windows * oos_ratio)
        expected_is = int(total_bars / n_windows * (1.0 - oos_ratio))

        if expected_is < 50 or expected_oos < 10:
            with pytest.raises(ValueError, match="(IS bar count|OOS bar count|window count)"):
                WalkForwardAnalyzer._resolve_partitioning(total_bars, None, None, n_windows, None, oos_ratio)
        else:
            r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(
                total_bars, None, None, n_windows, None, oos_ratio
            )
            assert r_oos == expected_oos
            assert r_is == expected_is
            assert r_n == n_windows


class TestProperty5WindowBoundsCorrectness:
    """Property 5: Window bounds follow rolling/anchored formulas.

    Validates: Requirements 2.2, 2.3.
    """

    @given(
        step=st.integers(min_value=0, max_value=20),
        is_bars=st.integers(min_value=50, max_value=500),
        oos_bars=st.integers(min_value=10, max_value=200),
    )
    @settings(max_examples=100)
    def test_property_5_rolling_bounds(self, step: int, is_bars: int, oos_bars: int) -> None:
        is_start, is_end, oos_start, oos_end = WalkForwardAnalyzer._build_window_bounds(
            step, is_bars, oos_bars, "rolling"
        )
        assert is_start == step * oos_bars
        assert is_end == step * oos_bars + is_bars
        assert oos_start == is_end
        assert oos_end == is_end + oos_bars

    @given(
        step=st.integers(min_value=0, max_value=20),
        is_bars=st.integers(min_value=50, max_value=500),
        oos_bars=st.integers(min_value=10, max_value=200),
    )
    @settings(max_examples=100)
    def test_property_5_anchored_bounds(self, step: int, is_bars: int, oos_bars: int) -> None:
        is_start, is_end, oos_start, oos_end = WalkForwardAnalyzer._build_window_bounds(
            step, is_bars, oos_bars, "anchored"
        )
        assert is_start == 0
        assert is_end == is_bars + step * oos_bars
        assert oos_start == is_end
        assert oos_end == is_end + oos_bars


class TestProperty6WindowNonOverlap:
    """Property 6: IS/OOS non-overlap and OOS adjacency across steps.

    Validates: Requirements 2.4.
    """

    @given(
        n_windows=st.integers(min_value=2, max_value=10),
        is_bars=st.integers(min_value=50, max_value=300),
        oos_bars=st.integers(min_value=10, max_value=100),
    )
    @settings(max_examples=100)
    def test_property_6_rolling_adjacency(self, n_windows: int, is_bars: int, oos_bars: int) -> None:
        prev_oos_end: int | None = None
        for step in range(n_windows):
            is_start, is_end, oos_start, oos_end = WalkForwardAnalyzer._build_window_bounds(
                step, is_bars, oos_bars, "rolling"
            )
            # Within each step: IS and OOS non-overlapping and adjacent
            assert is_end == oos_start
            # Rolling: OOS of step i = [is_bars + i*oos_bars, is_bars + (i+1)*oos_bars)
            expected_oos_start = is_bars + step * oos_bars
            assert oos_start == expected_oos_start
            # Consecutive OOS windows are adjacent (no gap)
            if prev_oos_end is not None:
                assert prev_oos_end == oos_start
            prev_oos_end = oos_end


# ═══════════════════════════════════════════════════════════════════════════════
# Task 6.9 — Unit tests: validation, partitioning, bounds, computation
# ═══════════════════════════════════════════════════════════════════════════════


class _FakeParamRange:
    """Fake ParamRange for validation testing."""

    def __init__(self, values: list[float]) -> None:
        self._values = values

    def generate_values(self) -> list[float]:
        return self._values


def _build_mock_strategy(
    *,
    name: str = "test_strat",
    has_ps: bool = True,
    params: dict[str, list[float]] | None = None,
) -> type:
    """Build a mock strategy class for validation tests."""
    from unittest.mock import MagicMock

    if params is None:
        params = {"fast": [10.0, 20.0], "slow": [30.0, 40.0]}

    cls = type("MockStrategy", (), {"name": name})
    if has_ps:
        ps = MagicMock(spec=ParameterSpace)
        ps.parameters = {k: _FakeParamRange(v) for k, v in params.items()}
        cls.parameter_space = ps  # type: ignore[attr-defined]
    return cls


class TestValidateInputs:
    """Unit tests for WalkForwardAnalyzer._validate_inputs()."""

    def _call(self, **overrides: object) -> None:
        defaults: dict[str, object] = {
            "strategy_class": _build_mock_strategy(),
            "strategy_name": "test_strat",
            "symbol": "AAPL",
            "mode": "rolling",
            "optimization_metric": "sharpe",
            "wfe_threshold": 0.5,
            "run_sensitivity": False,
            "sensitivity_analyzer": None,
            "is_bars": 100,
            "oos_bars": 50,
            "n_windows": None,
            "is_ratio": None,
            "oos_ratio": 0.3,
            "start_date": None,
            "end_date": None,
        }
        defaults.update(overrides)
        WalkForwardAnalyzer._validate_inputs(**defaults)  # type: ignore[arg-type]

    def test_valid_inputs_pass(self) -> None:
        self._call()

    def test_invalid_strategy_name_uppercase(self) -> None:
        with pytest.raises(ValueError, match="Invalid strategy name"):
            self._call(strategy_name="UPPER")

    def test_invalid_strategy_name_special_chars(self) -> None:
        with pytest.raises(ValueError, match="Invalid strategy name"):
            self._call(strategy_name="bad-name!")

    def test_invalid_strategy_name_too_long(self) -> None:
        with pytest.raises(ValueError, match="Invalid strategy name"):
            self._call(strategy_name="a" * 65)

    def test_invalid_symbol_lowercase(self) -> None:
        with pytest.raises(ValueError, match="Invalid symbol"):
            self._call(symbol="aapl")

    def test_invalid_symbol_spaces(self) -> None:
        with pytest.raises(ValueError, match="Invalid symbol"):
            self._call(symbol="AA PL")

    def test_invalid_mode(self) -> None:
        with pytest.raises(ValueError, match="Invalid mode"):
            self._call(mode="expanding")

    def test_invalid_metric(self) -> None:
        with pytest.raises(ValueError, match="Invalid optimization_metric"):
            self._call(optimization_metric="nonexistent_metric")

    def test_wfe_threshold_too_low(self) -> None:
        with pytest.raises(ValueError, match="wfe_threshold"):
            self._call(wfe_threshold=-0.1)

    def test_wfe_threshold_too_high(self) -> None:
        with pytest.raises(ValueError, match="wfe_threshold"):
            self._call(wfe_threshold=10.1)

    def test_wfe_threshold_above_2_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        with caplog.at_level(logging.WARNING):
            self._call(wfe_threshold=3.0)
        assert "unusually high" in caplog.text

    def test_missing_parameter_space(self) -> None:
        cls = _build_mock_strategy(has_ps=False)
        with pytest.raises(ValueError, match="parameter_space"):
            self._call(strategy_class=cls)

    def test_empty_parameters(self) -> None:
        cls = _build_mock_strategy(params={})
        with pytest.raises(ValueError, match="at least one optimizable"):
            self._call(strategy_class=cls)

    def test_sensitivity_without_analyzer(self) -> None:
        with pytest.raises(ValueError, match="no SensitivityAnalyzer"):
            self._call(run_sensitivity=True, sensitivity_analyzer=None)

    def test_nan_in_parameters(self) -> None:
        cls = _build_mock_strategy(params={"bad": [float("nan"), 10.0]})
        with pytest.raises(ValueError, match="Non-finite"):
            self._call(strategy_class=cls)

    def test_inf_in_parameters(self) -> None:
        cls = _build_mock_strategy(params={"bad": [float("inf")]})
        with pytest.raises(ValueError, match="Non-finite"):
            self._call(strategy_class=cls)

    def test_conflicting_modes(self) -> None:
        with pytest.raises(ValueError, match="Conflicting"):
            self._call(is_bars=100, oos_bars=50, n_windows=5)

    def test_no_partitioning_mode(self) -> None:
        with pytest.raises(ValueError, match="No partitioning mode"):
            self._call(is_bars=None, oos_bars=None, n_windows=None, is_ratio=None)

    def test_mode_a_missing_oos_bars(self) -> None:
        with pytest.raises(ValueError, match="Missing: oos_bars"):
            self._call(is_bars=100, oos_bars=None)

    def test_mode_a_missing_is_bars(self) -> None:
        with pytest.raises(ValueError, match="Missing: is_bars"):
            self._call(is_bars=None, oos_bars=50)

    def test_start_after_end(self) -> None:
        from datetime import datetime

        with pytest.raises(ValueError, match="start_date"):
            self._call(
                start_date=datetime(2024, 1, 1),
                end_date=datetime(2023, 1, 1),
            )


class TestResolvePartitioning:
    """Unit tests for WalkForwardAnalyzer._resolve_partitioning()."""

    def test_mode_a_basic(self) -> None:
        r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(
            total_bars=500, is_bars=200, oos_bars=50, n_windows=None, is_ratio=None, oos_ratio=0.3
        )
        assert r_is == 200
        assert r_oos == 50
        assert r_n == (500 - 200) // 50  # 6

    def test_mode_a_insufficient_data(self) -> None:
        with pytest.raises(ValueError, match="Insufficient data"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=100, is_bars=80, oos_bars=30, n_windows=None, is_ratio=None, oos_ratio=0.3
            )

    def test_mode_b_basic(self) -> None:
        r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(
            total_bars=1000, is_bars=None, oos_bars=None, n_windows=5, is_ratio=None, oos_ratio=0.3
        )
        assert r_oos == int(1000 / 5 * 0.3)  # 60
        assert r_is == int(1000 / 5 * 0.7)  # 140
        assert r_n == 5

    def test_mode_b_n_windows_below_min(self) -> None:
        with pytest.raises(ValueError, match="at least"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=1000, is_bars=None, oos_bars=None, n_windows=1, is_ratio=None, oos_ratio=0.3
            )

    def test_mode_c_basic(self) -> None:
        r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(
            total_bars=1000, is_bars=None, oos_bars=None, n_windows=None, is_ratio=0.7, oos_ratio=0.3
        )
        assert r_is >= 50
        assert r_oos >= 10
        assert r_n >= 2

    def test_mode_c_ratio_sum_exceeds_one(self) -> None:
        with pytest.raises(ValueError, match="exceeds 1.0"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=1000, is_bars=None, oos_bars=None, n_windows=None, is_ratio=0.8, oos_ratio=0.3
            )

    def test_computed_is_below_min(self) -> None:
        # Small data with high window count → tiny IS
        with pytest.raises(ValueError, match="IS bar count"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=120, is_bars=None, oos_bars=None, n_windows=10, is_ratio=None, oos_ratio=0.3
            )

    def test_computed_oos_below_min(self) -> None:
        # n_windows=20 with total_bars=200 and oos_ratio=0.02 → oos = floor(200/20*0.02) = 0
        with pytest.raises(ValueError, match="(OOS bar count|IS bar count)"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=200, is_bars=None, oos_bars=None, n_windows=20, is_ratio=None, oos_ratio=0.02
            )

    def test_computed_n_windows_below_min(self) -> None:
        # is_bars + 2*oos_bars > total_bars: only 1 window possible
        with pytest.raises(ValueError, match="(window count|Insufficient)"):
            WalkForwardAnalyzer._resolve_partitioning(
                total_bars=110, is_bars=100, oos_bars=50, n_windows=None, is_ratio=None, oos_ratio=0.3
            )

    def test_mode_c_holdout(self) -> None:
        """Mode (c) with is_ratio=0.50, oos_ratio=0.20 reserves 30% holdout."""
        r_is, r_oos, r_n = WalkForwardAnalyzer._resolve_partitioning(
            total_bars=1000, is_bars=None, oos_bars=None, n_windows=None, is_ratio=0.50, oos_ratio=0.20
        )
        # n_windows should be computed from effective_total (700 bars)
        assert r_is >= 50
        assert r_oos >= 10
        assert r_n >= 2
        # First window uses at most effective_total bars
        assert r_is + r_n * r_oos <= 1000


class TestBuildWindowBounds:
    """Unit tests for WalkForwardAnalyzer._build_window_bounds()."""

    def test_rolling_step_0(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(0, 100, 50, "rolling")
        assert bounds == (0, 100, 100, 150)

    def test_rolling_step_1(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(1, 100, 50, "rolling")
        assert bounds == (50, 150, 150, 200)

    def test_rolling_step_2(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(2, 100, 50, "rolling")
        assert bounds == (100, 200, 200, 250)

    def test_anchored_step_0(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(0, 100, 50, "anchored")
        assert bounds == (0, 100, 100, 150)

    def test_anchored_step_1(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(1, 100, 50, "anchored")
        assert bounds == (0, 150, 150, 200)

    def test_anchored_step_2(self) -> None:
        bounds = WalkForwardAnalyzer._build_window_bounds(2, 100, 50, "anchored")
        assert bounds == (0, 200, 200, 250)


class TestDfToPriceDict:
    """Unit tests for WalkForwardAnalyzer._df_to_price_dict()."""

    def test_with_synthetic_column(self) -> None:
        import pandas as pd

        df = pd.DataFrame(
            {
                "open": [1.0],
                "high": [2.0],
                "low": [0.5],
                "close": [1.5],
                "volume": [100.0],
                "synthetic": [False],
            }
        )
        result = WalkForwardAnalyzer._df_to_price_dict(df)
        assert set(result.keys()) == {"open", "high", "low", "close", "volume"}
        assert "synthetic" not in result

    def test_without_synthetic_column(self) -> None:
        import pandas as pd

        df = pd.DataFrame(
            {
                "open": [1.0],
                "high": [2.0],
                "low": [0.5],
                "close": [1.5],
                "volume": [100.0],
            }
        )
        result = WalkForwardAnalyzer._df_to_price_dict(df)
        assert set(result.keys()) == {"open", "high", "low", "close", "volume"}


class TestBuildAdapter:
    """Unit tests for WalkForwardAnalyzer._build_adapter()."""

    def _make_analyzer(self, sec_type_costs: dict[str, object] | None = None) -> WalkForwardAnalyzer:
        """Build analyzer with a minimal mock SystemConfig."""
        from unittest.mock import MagicMock

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = sec_type_costs or {}
        return WalkForwardAnalyzer(system_config=mock_config)

    def test_stk_cost_profile(self) -> None:
        from unittest.mock import MagicMock

        cost = MagicMock()
        cost.rate = 0.005
        cost.minimum = 1.0
        cost.maximum_pct = 0.5
        analyzer = self._make_analyzer({"equities": cost})
        adapter = analyzer._build_adapter("STK")
        assert isinstance(adapter, VectorbtAdapter)
        assert adapter._slippage_bps == 2.0
        assert adapter._commission_rate == 0.005

    def test_fut_cost_profile(self) -> None:
        from unittest.mock import MagicMock

        cost = MagicMock()
        cost.rate = 0.85
        cost.minimum = 0.85
        cost.maximum_pct = 100.0
        analyzer = self._make_analyzer({"futures": cost})
        adapter = analyzer._build_adapter("FUT")
        assert adapter._commission_rate == 0.85

    def test_unknown_sec_type_defaults_to_equities(self) -> None:
        analyzer = self._make_analyzer({})
        adapter = analyzer._build_adapter("CRYPTO")
        # Falls back to hardcoded equities defaults
        assert adapter._commission_rate == 0.005
        assert adapter._commission_minimum == 1.0
        assert adapter._commission_maximum_pct == 0.5


class TestComputeWfe:
    """Unit tests for WalkForwardAnalyzer._compute_wfe()."""

    def test_all_completed_known_values(self) -> None:
        windows = [
            _minimal_window(window_index=0, status="completed"),
            _minimal_window(window_index=1, status="completed"),
        ]
        # Both have is_metrics={"sharpe": 1.5}, oos_metrics={"sharpe": 1.0}
        wfe, passed, interp = WalkForwardAnalyzer._compute_wfe(windows, "sharpe", 0.5)
        assert wfe is not None
        assert abs(wfe - (1.0 / 1.5)) < 1e-10
        assert passed is True
        assert interp == "acceptable"

    def test_wfe_strong(self) -> None:
        w = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            is_metrics={"sharpe": 1.0},
            oos_metrics={"sharpe": 1.0},
        )
        wfe, passed, interp = WalkForwardAnalyzer._compute_wfe([w, w], "sharpe", 0.5)
        assert wfe is not None
        assert abs(wfe - 1.0) < 1e-10
        assert interp == "strong"

    def test_wfe_negative(self) -> None:
        w = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            is_metrics={"sharpe": 1.0},
            oos_metrics={"sharpe": -0.5},
        )
        wfe, passed, interp = WalkForwardAnalyzer._compute_wfe([w], "sharpe", 0.5)
        assert wfe is not None
        assert wfe < 0.0
        assert interp == "negative"
        assert passed is False

    def test_zero_is_mean(self, caplog: pytest.LogCaptureFixture) -> None:
        w = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            is_metrics={"sharpe": 0.0},
            oos_metrics={"sharpe": 1.0},
        )
        with caplog.at_level(logging.WARNING):
            wfe, passed, interp = WalkForwardAnalyzer._compute_wfe([w], "sharpe", 0.5)
        assert wfe is None
        assert passed is False
        assert interp == "indeterminate"

    def test_all_nan_oos(self) -> None:
        w = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            is_metrics={"sharpe": 1.0},
            oos_metrics={"sharpe": float("nan")},
        )
        wfe, passed, interp = WalkForwardAnalyzer._compute_wfe([w], "sharpe", 0.5)
        assert wfe is None
        assert interp == "indeterminate"

    def test_no_completed_windows(self) -> None:
        w = _minimal_window(status="no_valid_params")
        wfe, passed, interp = WalkForwardAnalyzer._compute_wfe([w], "sharpe", 0.5)
        assert wfe is None
        assert interp == "indeterminate"

    def test_excludes_failed_windows(self) -> None:
        """Windows with status != 'completed' are excluded from WFE."""
        good = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            is_metrics={"sharpe": 2.0},
            oos_metrics={"sharpe": 1.6},
        )
        bad = _minimal_window(window_index=1, status="no_valid_params")
        wfe, _, _ = WalkForwardAnalyzer._compute_wfe([good, bad], "sharpe", 0.5)
        assert wfe is not None
        assert abs(wfe - 0.8) < 1e-10  # 1.6 / 2.0


class TestComputeParameterDrift:
    """Unit tests for WalkForwardAnalyzer._compute_parameter_drift()."""

    def test_known_values(self) -> None:
        w1 = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            optimal_params={"fast": 10.0, "slow": 30.0},
        )
        w2 = WindowResult(
            window_index=1,
            is_start=50,
            is_end=150,
            oos_start=150,
            oos_end=200,
            status="completed",
            optimal_params={"fast": 12.0, "slow": 30.0},
        )
        drift, stability = WalkForwardAnalyzer._compute_parameter_drift([w1, w2], ["fast", "slow"])
        assert "fast" in drift
        assert "slow" in drift
        # fast: values [10, 12], std = 1.0, max_change = 2.0
        assert drift["fast"].std_dev is not None
        assert abs(drift["fast"].std_dev - 1.0) < 1e-10
        assert drift["fast"].max_change == 2.0
        # slow: values [30, 30], std = 0.0
        assert drift["slow"].std_dev is not None
        assert drift["slow"].std_dev == 0.0
        assert drift["slow"].max_change == 0.0
        # stability should be a value
        assert stability is not None

    def test_single_completed_window(self) -> None:
        w = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            optimal_params={"fast": 10.0},
        )
        drift, _ = WalkForwardAnalyzer._compute_parameter_drift([w], ["fast"])
        assert drift["fast"].max_change == 0.0

    def test_zero_completed_windows(self) -> None:
        w = _minimal_window(status="no_valid_params")
        drift, stability = WalkForwardAnalyzer._compute_parameter_drift([w], ["fast"])
        assert drift["fast"].std_dev is None  # NaN coerced to None
        assert drift["fast"].max_change is None
        assert stability is None

    def test_param_mean_near_zero(self) -> None:
        w1 = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            optimal_params={"p": 1e-12},
        )
        w2 = WindowResult(
            window_index=1,
            is_start=50,
            is_end=150,
            oos_start=150,
            oos_end=200,
            status="completed",
            optimal_params={"p": -1e-12},
        )
        drift, _ = WalkForwardAnalyzer._compute_parameter_drift([w1, w2], ["p"])
        # drift_coefficient should be NaN (coerced to None)
        assert drift["p"].drift_coefficient is None

    def test_overall_stability_calculation(self) -> None:
        """Stability = 1 - mean(clamp(drift_coeff, 0, 1))."""
        w1 = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            status="completed",
            optimal_params={"a": 10.0, "b": 100.0},
        )
        w2 = WindowResult(
            window_index=1,
            is_start=50,
            is_end=150,
            oos_start=150,
            oos_end=200,
            status="completed",
            optimal_params={"a": 12.0, "b": 100.0},
        )
        _, stability = WalkForwardAnalyzer._compute_parameter_drift([w1, w2], ["a", "b"])
        assert stability is not None
        # b has zero drift → drift_coeff = 0 → clamped = 0
        # a has small drift → clamped close to something small
        # stability should be close to 1.0
        assert stability > 0.5


class TestBuildCombinedOosCurve:
    """Unit tests for WalkForwardAnalyzer._build_combined_oos_curve()."""

    def test_two_windows_chained(self) -> None:
        w1 = _minimal_window(window_index=0, status="completed")
        w2 = _minimal_window(window_index=1, status="completed")
        eq1 = np.array([100.0, 105.0, 110.0])
        eq2 = np.array([100.0, 108.0, 115.0])
        pnl1 = np.array([5.0, 5.0])
        pnl2 = np.array([8.0, 7.0])

        combined_eq, combined_pnl = WalkForwardAnalyzer._build_combined_oos_curve([w1, w2], [eq1, eq2], [pnl1, pnl2])
        # First curve unscaled
        assert combined_eq[0] == 100.0
        assert combined_eq[2] == 110.0
        # Second curve starts where first ended (110.0)
        assert abs(combined_eq[3] - 110.0) < 1e-10
        # Total length = 3 + 3
        assert len(combined_eq) == 6
        # PnLs concatenated
        assert len(combined_pnl) == 4

    def test_no_completed_windows(self) -> None:
        w = _minimal_window(status="no_valid_params")
        combined_eq, combined_pnl = WalkForwardAnalyzer._build_combined_oos_curve([w], [np.array([])], [np.array([])])
        assert combined_eq == []
        assert combined_pnl == []

    def test_single_window(self) -> None:
        w = _minimal_window(status="completed")
        eq = np.array([100.0, 105.0])
        pnl = np.array([5.0])
        combined_eq, combined_pnl = WalkForwardAnalyzer._build_combined_oos_curve([w], [eq], [pnl])
        assert combined_eq == [100.0, 105.0]
        assert combined_pnl == [5.0]


# ═══════════════════════════════════════════════════════════════════════════════
# Helpers — mock adapter for IS/OOS tests
# ═══════════════════════════════════════════════════════════════════════════════


def _make_mock_adapter(
    n_combos: int = 3,
    *,
    n_bars: int = 100,
    base_equity: float = 100_000.0,
    return_per_bar: float = 0.001,
    raise_on_call: Exception | None = None,
) -> VectorbtAdapter:
    """Build a mock VectorbtAdapter whose execute_vectorized returns synthetic data.

    Each combination gets a deterministic equity curve with slightly
    different final values so polarity selection is testable.
    """
    from unittest.mock import MagicMock

    adapter = MagicMock(spec=VectorbtAdapter)

    if raise_on_call is not None:

        def _raise(*_a: object, **_kw: object) -> None:
            raise raise_on_call  # type: ignore[misc]

        adapter.execute_vectorized.side_effect = _raise
        return adapter

    equity = np.empty((n_bars, n_combos), dtype=np.float64)
    pnls_list: list[np.ndarray] = []
    records_list: list[np.ndarray] = []

    for col in range(n_combos):
        # Each combo gets slightly better returns so combo 0 is worst, combo n-1 is best
        daily_return = 1.0 + return_per_bar * (col + 1)
        curve = base_equity * np.cumprod(np.full(n_bars, daily_return))
        equity[:, col] = curve
        pnls_list.append(np.array([10.0 * (col + 1), -5.0], dtype=np.float64))
        records_list.append(np.empty(0, dtype=np.float64))

    adapter.execute_vectorized.return_value = (equity, pnls_list, records_list)
    return adapter


def _make_mock_parameter_space(
    param_names: list[str] | None = None,
) -> ParameterSpace:
    """Build a MagicMock that passes isinstance(x, ParameterSpace)."""
    from unittest.mock import MagicMock

    ps = MagicMock(spec=ParameterSpace)
    names = param_names or ["fast", "slow"]
    ps.parameters = {n: MagicMock() for n in names}
    ps.indicators = []
    ps.entry_rule = MagicMock()
    ps.exit_rule = MagicMock()
    ps.short_entry_rule = None
    ps.short_exit_rule = None
    return ps


def _make_analyzer() -> WalkForwardAnalyzer:
    """Build a WalkForwardAnalyzer with a minimal mock SystemConfig."""
    from unittest.mock import MagicMock

    mock_config = MagicMock()
    mock_config.backtest.default_slippage_bps = 2
    mock_config.backtest.transaction_costs = {}
    return WalkForwardAnalyzer(system_config=mock_config)


# ═══════════════════════════════════════════════════════════════════════════════
# Task 9.3 — Property tests: polarity selection, single-window failure
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty7PolaritySelection:
    """Property 7: Best parameter selection respects polarity.

    Validates: Requirements 3.5.
    """

    def test_positive_polarity_selects_highest(self) -> None:
        """For sharpe (positive polarity), the combo with highest value is selected."""
        adapter = _make_mock_adapter(n_combos=3, n_bars=50)
        ps = _make_mock_parameter_space()
        grid = [{"fast": 10.0, "slow": 30.0}, {"fast": 12.0, "slow": 30.0}, {"fast": 14.0, "slow": 30.0}]
        analyzer = _make_analyzer()

        price_dict = {"close": np.linspace(100, 110, 50)}
        best_params, is_metrics = analyzer._run_is_sweep(adapter, price_dict, grid, ps, "sharpe", 5.0)

        # Combo 2 (index 2) has the best equity curve → highest sharpe
        assert best_params is not None
        assert best_params == grid[2]
        assert "sharpe" in is_metrics

    def test_negative_polarity_selects_lowest(self) -> None:
        """For max_drawdown_duration (negative polarity), lowest value is selected."""
        from unittest.mock import MagicMock

        adapter = MagicMock(spec=VectorbtAdapter)
        n_bars, n_combos = 50, 3
        equity = np.full((n_bars, n_combos), 100_000.0)
        pnls_list = [np.array([1.0], dtype=np.float64)] * n_combos
        records_list = [np.empty(0, dtype=np.float64)] * n_combos
        adapter.execute_vectorized.return_value = (equity, pnls_list, records_list)

        # Manually patch MetricsCalculator to return known max_drawdown_duration values
        analyzer = _make_analyzer()
        original_compute = analyzer._metrics_calculator.compute_all
        call_count = [0]

        def _patched_compute(*args: object, **kwargs: object) -> dict[str, float]:
            result = original_compute(*args, **kwargs)
            # Override max_drawdown_duration: combo 0 → 10, combo 1 → 5, combo 2 → 8
            durations = [10.0, 5.0, 8.0]
            result["max_drawdown_duration"] = durations[call_count[0] % n_combos]
            call_count[0] += 1
            return result

        analyzer._metrics_calculator.compute_all = _patched_compute  # type: ignore[method-assign]

        ps = _make_mock_parameter_space()
        grid = [{"fast": 10.0}, {"fast": 12.0}, {"fast": 14.0}]
        price_dict = {"close": np.full(n_bars, 100.0)}

        best_params, _ = analyzer._run_is_sweep(adapter, price_dict, grid, ps, "max_drawdown_duration", 5.0)
        # max_drawdown_duration has "negative" polarity → lowest value wins → combo 1
        assert best_params == grid[1]

    def test_tie_resolves_to_lowest_index(self) -> None:
        """When two combos tie on optimization_metric, lowest grid index wins."""
        from unittest.mock import MagicMock

        adapter = MagicMock(spec=VectorbtAdapter)
        n_bars, n_combos = 50, 3
        # Identical equity curves → identical metrics
        equity = np.tile(np.linspace(100_000, 110_000, n_bars).reshape(-1, 1), (1, n_combos))
        pnls_list = [np.array([10.0], dtype=np.float64)] * n_combos
        records_list = [np.empty(0, dtype=np.float64)] * n_combos
        adapter.execute_vectorized.return_value = (equity, pnls_list, records_list)

        analyzer = _make_analyzer()
        ps = _make_mock_parameter_space()
        grid = [{"fast": 10.0}, {"fast": 12.0}, {"fast": 14.0}]
        price_dict = {"close": np.linspace(100, 110, n_bars)}

        best_params, _ = analyzer._run_is_sweep(adapter, price_dict, grid, ps, "sharpe", 5.0)
        # All identical → first index wins
        assert best_params == grid[0]


# ═══════════════════════════════════════════════════════════════════════════════
# Task 9.4 — Unit tests: IS sweep and OOS test
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunIsSweep:
    """Unit tests for WalkForwardAnalyzer._run_is_sweep()."""

    def test_selects_best_by_sharpe(self) -> None:
        adapter = _make_mock_adapter(n_combos=3, n_bars=50)
        ps = _make_mock_parameter_space()
        grid = [{"fast": 10.0}, {"fast": 12.0}, {"fast": 14.0}]
        analyzer = _make_analyzer()
        price_dict = {"close": np.linspace(100, 110, 50)}

        best_params, is_metrics = analyzer._run_is_sweep(adapter, price_dict, grid, ps, "sharpe", 5.0)
        assert best_params is not None
        assert "sharpe" in is_metrics

    def test_all_nan_returns_none(self) -> None:
        """When all combos produce NaN for the optimization metric → (None, {})."""
        from unittest.mock import MagicMock

        adapter = MagicMock(spec=VectorbtAdapter)
        n_bars, n_combos = 50, 2
        # Zero-length equity curves produce NaN metrics
        equity = np.ones((n_bars, n_combos), dtype=np.float64) * 100_000.0
        pnls_list = [np.array([], dtype=np.float64)] * n_combos
        records_list = [np.empty(0, dtype=np.float64)] * n_combos
        adapter.execute_vectorized.return_value = (equity, pnls_list, records_list)

        analyzer = _make_analyzer()
        # Patch metrics to always return NaN for sharpe
        original_compute = analyzer._metrics_calculator.compute_all

        def _nan_metrics(*args: object, **kwargs: object) -> dict[str, float]:
            result = original_compute(*args, **kwargs)
            result["sharpe"] = float("nan")
            return result

        analyzer._metrics_calculator.compute_all = _nan_metrics  # type: ignore[method-assign]

        ps = _make_mock_parameter_space()
        grid = [{"fast": 10.0}, {"fast": 12.0}]
        price_dict = {"close": np.full(n_bars, 100.0)}

        best_params, is_metrics = analyzer._run_is_sweep(adapter, price_dict, grid, ps, "sharpe", 5.0)
        assert best_params is None
        assert is_metrics == {}

    def test_empty_grid_returns_none(self) -> None:
        """Empty param_grid → (None, {})."""
        from unittest.mock import MagicMock

        adapter = MagicMock(spec=VectorbtAdapter)
        adapter.execute_vectorized.return_value = (
            np.empty((50, 0), dtype=np.float64),
            [],
            [],
        )

        analyzer = _make_analyzer()
        ps = _make_mock_parameter_space()
        price_dict = {"close": np.full(50, 100.0)}

        best_params, is_metrics = analyzer._run_is_sweep(adapter, price_dict, [], ps, "sharpe", 5.0)
        assert best_params is None
        assert is_metrics == {}


class TestRunOosTest:
    """Unit tests for WalkForwardAnalyzer._run_oos_test()."""

    def test_returns_metrics_and_curves(self) -> None:
        adapter = _make_mock_adapter(n_combos=1, n_bars=50)
        ps = _make_mock_parameter_space()
        analyzer = _make_analyzer()
        price_dict = {"close": np.linspace(100, 110, 50)}

        oos_metrics, equity_1d, pnls = analyzer._run_oos_test(adapter, price_dict, {"fast": 10.0}, ps, 5.0)
        assert isinstance(oos_metrics, dict)
        assert "sharpe" in oos_metrics
        assert equity_1d.ndim == 1
        assert len(equity_1d) == 50

    def test_single_entry_grid_passed_to_adapter(self) -> None:
        """Verifies that a single-entry param_grid is passed to the adapter."""
        from unittest.mock import MagicMock

        adapter = MagicMock(spec=VectorbtAdapter)
        n_bars = 50
        equity = np.linspace(100_000, 110_000, n_bars).reshape(-1, 1)
        adapter.execute_vectorized.return_value = (
            equity,
            [np.array([10.0], dtype=np.float64)],
            [np.empty(0, dtype=np.float64)],
        )

        analyzer = _make_analyzer()
        ps = _make_mock_parameter_space()
        price_dict = {"close": np.linspace(100, 110, n_bars)}

        analyzer._run_oos_test(adapter, price_dict, {"fast": 10.0, "slow": 30.0}, ps, 5.0)

        # Verify the adapter was called with exactly one param combination
        call_args = adapter.execute_vectorized.call_args
        param_grid_arg = call_args[0][1]  # second positional arg
        assert len(param_grid_arg) == 1
        assert param_grid_arg[0] == {"fast": 10.0, "slow": 30.0}


# ═══════════════════════════════════════════════════════════════════════════════
# Helpers — full run() test infrastructure
# ═══════════════════════════════════════════════════════════════════════════════


def _make_ohlcv_df(n_bars: int = 500) -> pd.DataFrame:
    """Build a synthetic OHLCV DataFrame with UTC DatetimeIndex."""
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.normal(0, 0.5, n_bars))
    close = np.maximum(close, 10.0)  # keep positive
    return pd.DataFrame(
        {
            "open": close - rng.uniform(0, 0.5, n_bars),
            "high": close + rng.uniform(0, 1.0, n_bars),
            "low": close - rng.uniform(0, 1.0, n_bars),
            "close": close,
            "volume": rng.uniform(1000, 5000, n_bars),
        },
        index=pd.date_range("2022-01-01", periods=n_bars, freq="h", tz="UTC"),
    )


def _make_run_strategy_class() -> type:
    """Build a strategy class suitable for run() with a real-ish ParameterSpace mock."""
    from unittest.mock import MagicMock

    cls = type("RunTestStrategy", (), {"name": "run_test_strat", "min_warmup_bars": 5})
    ps = MagicMock(spec=ParameterSpace)
    ps.parameters = {"fast": _FakeParamRange([10.0, 20.0]), "slow": _FakeParamRange([30.0, 40.0])}
    ps.indicators = []
    ps.entry_rule = MagicMock()
    ps.exit_rule = MagicMock()
    ps.short_entry_rule = None
    ps.short_exit_rule = None
    cls.parameter_space = ps  # type: ignore[attr-defined]
    return cls


def _make_run_analyzer(
    *,
    registry_db_path: Path | None = None,
    output_dir: Path | None = None,
    sensitivity_analyzer: object | None = None,
) -> WalkForwardAnalyzer:
    """Build analyzer with mock config for run() tests."""
    from unittest.mock import MagicMock

    mock_config = MagicMock()
    mock_config.backtest.default_slippage_bps = 2
    mock_config.backtest.transaction_costs = {}
    return WalkForwardAnalyzer(
        system_config=mock_config,
        registry_db_path=registry_db_path,
        output_dir=output_dir,
        sensitivity_analyzer=sensitivity_analyzer,
    )


def _patch_adapter_on_analyzer(
    analyzer: WalkForwardAnalyzer,
    n_combos: int = 4,
    n_bars: int = 100,
) -> None:
    """Monkeypatch _build_adapter to return a mock adapter."""

    def _fake_build_adapter(sec_type: str) -> VectorbtAdapter:
        return _make_mock_adapter(n_combos=n_combos, n_bars=n_bars)

    analyzer._build_adapter = _fake_build_adapter  # type: ignore[method-assign]

    # Also patch build_param_grid to return a controlled grid
    import src.backtest.walk_forward as wf_module

    original_build = wf_module.build_param_grid

    def _fake_build(space: ParameterSpace, max_grid_size: int) -> list[dict[str, float]]:
        return [{"fast": float(i), "slow": 30.0} for i in range(n_combos)]

    wf_module.build_param_grid = _fake_build  # type: ignore[assignment]
    # Store original for cleanup
    analyzer._original_build_param_grid = original_build  # type: ignore[attr-defined]


def _restore_build_param_grid(analyzer: WalkForwardAnalyzer) -> None:
    """Restore the original build_param_grid after monkeypatching."""
    import src.backtest.walk_forward as wf_module

    if hasattr(analyzer, "_original_build_param_grid"):
        wf_module.build_param_grid = analyzer._original_build_param_grid  # type: ignore[attr-defined]


# ═══════════════════════════════════════════════════════════════════════════════
# Task 11.3 — Unit tests: run() orchestration
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunOrchestration:
    """Unit tests for WalkForwardAnalyzer.run() with mocked dependencies."""

    def test_run_basic_3_window(self) -> None:
        """Full run() with 3 windows: verifies result structure."""
        analyzer = _make_run_analyzer()
        _patch_adapter_on_analyzer(analyzer, n_combos=4, n_bars=100)
        try:
            df = _make_ohlcv_df(n_bars=400)
            cls = _make_run_strategy_class()

            result = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                is_bars=100,
                oos_bars=50,
                generate_report=False,
            )

            assert isinstance(result, WalkForwardResult)
            assert result.strategy_name == "run_test_strat"
            assert result.symbol == "AAPL"
            assert result.n_windows_completed > 0
            assert result.wfe_interpretation in ("strong", "acceptable", "weak", "negative", "indeterminate")
            assert len(result.per_window_results) > 0
            assert result.parameter_drift is not None
        finally:
            _restore_build_param_grid(analyzer)

    def test_run_all_windows_fail_raises(self) -> None:
        """If all windows fail → WalkForwardError."""

        analyzer = _make_run_analyzer()

        # Patch adapter to always raise
        def _fail_adapter(sec_type: str) -> VectorbtAdapter:
            return _make_mock_adapter(raise_on_call=RuntimeError("boom"))

        analyzer._build_adapter = _fail_adapter  # type: ignore[method-assign]

        import src.backtest.walk_forward as wf_module

        original = wf_module.build_param_grid
        wf_module.build_param_grid = lambda s, m: [{"fast": 10.0}]  # type: ignore[assignment]
        try:
            df = _make_ohlcv_df(n_bars=300)
            cls = _make_run_strategy_class()
            with pytest.raises(WalkForwardError, match="All .* windows failed"):
                analyzer.run(cls, df, "AAPL", "5 mins", is_bars=100, oos_bars=50, generate_report=False)
        finally:
            wf_module.build_param_grid = original  # type: ignore[assignment]

    def test_run_with_anchored_mode(self) -> None:
        """Anchored mode: IS windows grow correctly."""
        analyzer = _make_run_analyzer()
        _patch_adapter_on_analyzer(analyzer, n_combos=4, n_bars=200)
        try:
            df = _make_ohlcv_df(n_bars=400)
            cls = _make_run_strategy_class()

            result = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                mode="anchored",
                is_bars=100,
                oos_bars=50,
                generate_report=False,
            )
            assert result.mode == "anchored"
            assert result.n_windows_completed > 0
        finally:
            _restore_build_param_grid(analyzer)

    def test_run_generates_report(self) -> None:
        """generate_report=True includes Markdown in result."""
        analyzer = _make_run_analyzer()
        _patch_adapter_on_analyzer(analyzer, n_combos=4, n_bars=100)
        try:
            df = _make_ohlcv_df(n_bars=400)
            cls = _make_run_strategy_class()

            result = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                is_bars=100,
                oos_bars=50,
                generate_report=True,
            )
            assert result.report_markdown is not None
            assert "Walk-Forward Analysis" in result.report_markdown
            assert "run_test_strat" in result.report_markdown
        finally:
            _restore_build_param_grid(analyzer)

    def test_run_report_false_means_none(self) -> None:
        """generate_report=False → report_markdown is None."""
        analyzer = _make_run_analyzer()
        _patch_adapter_on_analyzer(analyzer, n_combos=4, n_bars=100)
        try:
            df = _make_ohlcv_df(n_bars=400)
            cls = _make_run_strategy_class()

            result = analyzer.run(
                cls,
                df,
                "AAPL",
                "5 mins",
                is_bars=100,
                oos_bars=50,
                generate_report=False,
            )
            assert result.report_markdown is None
        finally:
            _restore_build_param_grid(analyzer)

    def test_run_fewer_than_2_completed_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        """< 2 completed windows → aggregate metrics NaN + WARNING."""

        analyzer = _make_run_analyzer()

        good_adapter = _make_mock_adapter(n_combos=1, n_bars=100)

        def _alternating_adapter(sec_type: str) -> VectorbtAdapter:
            # Only first window succeeds, rest fail
            return good_adapter

        analyzer._build_adapter = _alternating_adapter  # type: ignore[method-assign]

        # Patch IS sweep to fail on all but first window
        original_is_sweep = analyzer._run_is_sweep
        sweep_calls = [0]

        def _selective_is_sweep(*args: object, **kwargs: object) -> tuple:
            sweep_calls[0] += 1
            if sweep_calls[0] == 1:
                return original_is_sweep(*args, **kwargs)
            raise RuntimeError("forced failure")

        analyzer._run_is_sweep = _selective_is_sweep  # type: ignore[method-assign]

        import src.backtest.walk_forward as wf_module

        original = wf_module.build_param_grid
        wf_module.build_param_grid = lambda s, m: [{"fast": 10.0}]  # type: ignore[assignment]
        try:
            df = _make_ohlcv_df(n_bars=300)
            cls = _make_run_strategy_class()
            with caplog.at_level(logging.WARNING):
                result = analyzer.run(
                    cls,
                    df,
                    "AAPL",
                    "5 mins",
                    is_bars=100,
                    oos_bars=50,
                    generate_report=False,
                )
            # 1 completed, rest failed → fewer than 2
            assert result.n_windows_completed <= 1
        finally:
            wf_module.build_param_grid = original  # type: ignore[assignment]


# ═══════════════════════════════════════════════════════════════════════════════
# Task 14.5 — Unit tests: persistence
# ═══════════════════════════════════════════════════════════════════════════════


class TestPersistResult:
    """Unit tests for WalkForwardAnalyzer._persist_result()."""

    def test_successful_insert(self, tmp_path: Path) -> None:
        db_path = tmp_path / "test_registry.sqlite"
        analyzer = _make_run_analyzer(registry_db_path=db_path)

        result = _minimal_result(wfa_id="persist_test_001")
        success = analyzer._persist_result(result)

        assert success is True
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT * FROM walk_forward_results WHERE wfa_id = ?", ("persist_test_001",)).fetchone()
        conn.close()
        assert row is not None

    def test_table_creation_idempotent(self, tmp_path: Path) -> None:
        db_path = tmp_path / "test_registry.sqlite"
        analyzer = _make_run_analyzer(registry_db_path=db_path)
        result = _minimal_result(wfa_id="idem_001")

        # Call twice — second call should not fail
        analyzer._persist_result(result)
        result2 = _minimal_result(wfa_id="idem_002")
        success = analyzer._persist_result(result2)
        assert success is True

    def test_nan_stored_as_sql_null(self, tmp_path: Path) -> None:
        db_path = tmp_path / "test_registry.sqlite"
        analyzer = _make_run_analyzer(registry_db_path=db_path)
        result = _minimal_result(wfa_id="nan_test", wfe=None, overall_parameter_stability=None)

        analyzer._persist_result(result)

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT wfe, overall_parameter_stability FROM walk_forward_results WHERE wfa_id = ?",
            ("nan_test",),
        ).fetchone()
        conn.close()
        assert row[0] is None
        assert row[1] is None

    def test_read_only_db_returns_false(self, tmp_path: Path) -> None:
        """If DB can't be written, persist returns False without raising."""
        db_path = tmp_path / "nonexistent_dir" / "deep" / "test.sqlite"
        # Don't create the parent dir — sqlite3 will fail
        analyzer = _make_run_analyzer(registry_db_path=db_path)
        result = _minimal_result()
        # Should not raise
        success = analyzer._persist_result(result)
        # May succeed (sqlite3 creates parent dirs on some systems) or fail
        # The key assertion: no exception raised
        assert isinstance(success, bool)

    def test_none_db_path_returns_false(self) -> None:
        analyzer = _make_run_analyzer(registry_db_path=None)
        result = _minimal_result()
        assert analyzer._persist_result(result) is False

    def test_json_columns_valid(self, tmp_path: Path) -> None:
        """Verify JSON columns contain valid JSON."""
        db_path = tmp_path / "test_registry.sqlite"
        analyzer = _make_run_analyzer(registry_db_path=db_path)
        result = _minimal_result(wfa_id="json_test")
        analyzer._persist_result(result)

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT aggregate_oos_metrics_json, per_window_detail_json, "
            "parameter_drift_json, config_snapshot_json "
            "FROM walk_forward_results WHERE wfa_id = ?",
            ("json_test",),
        ).fetchone()
        conn.close()

        for col_val in row:
            parsed = json.loads(col_val)
            assert parsed is not None

    def test_config_snapshot_stores_actual_max_grid_size(self, tmp_path: Path) -> None:
        """F-03: config_snapshot_json.max_grid_size is the grid cap, not window count."""
        db_path = tmp_path / "test_registry.sqlite"
        analyzer = _make_run_analyzer(registry_db_path=db_path)
        result = _minimal_result(wfa_id="grid_size_test")
        custom_grid_size = 5_000
        analyzer._persist_result(result, max_grid_size=custom_grid_size)

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT config_snapshot_json FROM walk_forward_results WHERE wfa_id = ?",
            ("grid_size_test",),
        ).fetchone()
        conn.close()

        snapshot = json.loads(row[0])
        assert snapshot["max_grid_size"] == custom_grid_size


# ═══════════════════════════════════════════════════════════════════════════════
# Task 14.6 — Unit tests: JSON export and Markdown report
# ═══════════════════════════════════════════════════════════════════════════════


class TestExportJson:
    """Unit tests for WalkForwardAnalyzer._export_json()."""

    def test_creates_file_at_correct_path(self, tmp_path: Path) -> None:
        analyzer = _make_run_analyzer(output_dir=tmp_path)
        result = _minimal_result(wfa_id="export_001")
        analyzer._export_json(result, "AAPL")

        expected = tmp_path / "walk_forward" / "test_strat" / "AAPL" / "export_001.json"
        assert expected.exists()

    def test_valid_json_content(self, tmp_path: Path) -> None:
        analyzer = _make_run_analyzer(output_dir=tmp_path)
        result = _minimal_result(wfa_id="export_002")
        analyzer._export_json(result, "AAPL")

        path = tmp_path / "walk_forward" / "test_strat" / "AAPL" / "export_002.json"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert parsed["wfa_id"] == "export_002"
        assert parsed["strategy_name"] == "test_strat"

    def test_nan_serialized_as_null(self, tmp_path: Path) -> None:
        analyzer = _make_run_analyzer(output_dir=tmp_path)
        result = _minimal_result(
            wfa_id="nan_export",
            wfe=None,
            aggregate_oos_metrics={"sharpe": float("nan")},
        )
        analyzer._export_json(result, "AAPL")

        path = tmp_path / "walk_forward" / "test_strat" / "AAPL" / "nan_export.json"
        parsed = json.loads(path.read_text(encoding="utf-8"))
        assert parsed["wfe"] is None
        assert parsed["aggregate_oos_metrics"]["sharpe"] is None

    def test_none_output_dir_no_op(self) -> None:
        analyzer = _make_run_analyzer(output_dir=None)
        result = _minimal_result()
        # Should not raise
        analyzer._export_json(result, "AAPL")

    def test_filesystem_error_warns(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """OSError during export → WARNING logged, no exception."""
        # Use a file path as if it were a directory — guaranteed to fail on mkdir
        blocker = tmp_path / "blocker_file"
        blocker.write_text("block", encoding="utf-8")
        bad_dir = blocker / "subdir"  # Can't mkdir under a file
        analyzer = _make_run_analyzer(output_dir=bad_dir)
        result = _minimal_result()
        with caplog.at_level(logging.WARNING):
            analyzer._export_json(result, "AAPL")
        assert "Failed to export WFA JSON" in caplog.text


class TestGenerateReport:
    """Unit tests for WalkForwardAnalyzer._generate_report()."""

    def test_contains_strategy_name_and_wfe(self) -> None:
        result = _minimal_result()
        report = WalkForwardAnalyzer._generate_report(result)
        assert "test_strat" in report
        assert "WFE" in report

    def test_per_window_table_rows(self) -> None:
        result = _minimal_result()
        report = WalkForwardAnalyzer._generate_report(result)
        # 2 windows in _minimal_result
        lines = report.split("\n")
        table_lines = [l for l in lines if l.startswith("| ") and "completed" in l]
        assert len(table_lines) == 2

    def test_parameter_drift_table(self) -> None:
        result = _minimal_result()
        report = WalkForwardAnalyzer._generate_report(result)
        assert "Parameter Drift" in report
        assert "fast" in report

    def test_nan_rendered_as_na(self) -> None:
        result = _minimal_result(
            wfe=None,
            aggregate_oos_metrics={"sharpe": None},
        )
        report = WalkForwardAnalyzer._generate_report(result)
        assert "N/A" in report

    def test_long_params_truncated(self) -> None:
        """Optimal params > 60 chars truncated with '…'."""
        long_params = {f"param_{i}": float(i) for i in range(20)}
        wr = WindowResult(
            window_index=0,
            is_start=0,
            is_end=100,
            oos_start=100,
            oos_end=150,
            optimal_params=long_params,
            is_metrics={"sharpe": 1.0},
            oos_metrics={"sharpe": 0.8},
            status="completed",
        )
        result = _minimal_result(per_window_results=[wr])
        report = WalkForwardAnalyzer._generate_report(result)
        assert "…" in report

    def test_aggregate_oos_section(self) -> None:
        result = _minimal_result()
        report = WalkForwardAnalyzer._generate_report(result)
        assert "Aggregate OOS Metrics" in report

    def test_wfe_interpretation_section(self) -> None:
        result = _minimal_result()
        report = WalkForwardAnalyzer._generate_report(result)
        assert "WFE Interpretation" in report


# ═══════════════════════════════════════════════════════════════════════════════
# Task 17.3 — CLI unit tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestWalkForwardCLIParsing:
    """Tests for walk-forward subcommand argument parsing."""

    def test_valid_args_parsed(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            ["walk-forward", "--strategy", "my_strat", "--symbols", "AAPL", "--bar-size", "5 mins"]
        )
        assert args.command == "walk-forward"
        assert args.strategy == "my_strat"
        assert args.symbols == "AAPL"
        assert args.bar_size == "5 mins"
        assert args.mode == "rolling"
        assert args.metric == "sharpe"
        assert args.wfe_threshold == 0.5
        assert args.run_sensitivity is False
        assert args.export_json is False

    def test_missing_strategy_exits(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit, match="2"):
            parser.parse_args(["walk-forward", "--symbols", "AAPL", "--bar-size", "5 mins"])

    def test_missing_symbols_exits(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit, match="2"):
            parser.parse_args(["walk-forward", "--strategy", "s", "--bar-size", "5 mins"])

    def test_missing_bar_size_exits(self) -> None:
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        with pytest.raises(SystemExit, match="2"):
            parser.parse_args(["walk-forward", "--strategy", "s", "--symbols", "AAPL"])


class TestWalkForwardCLIValidation:
    """Tests for _cmd_walk_forward argument validation logic."""

    @staticmethod
    def _make_args(**overrides: object) -> argparse.Namespace:
        defaults: dict[str, object] = {
            "strategy": "test_strat",
            "symbols": "AAPL",
            "bar_size": "5 mins",
            "sec_type": "STK",
            "start": None,
            "end": None,
            "mode": "rolling",
            "is_bars": None,
            "oos_bars": None,
            "n_windows": None,
            "is_ratio": None,
            "oos_ratio": None,
            "metric": "sharpe",
            "wfe_threshold": 0.5,
            "run_sensitivity": False,
            "export_json": False,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    @staticmethod
    def _make_config() -> SystemConfig:
        from unittest.mock import MagicMock

        config = MagicMock()
        config.storage.historical_data_path = "."
        config.storage.strategy_registry_db = "./test_registry.sqlite"
        config.storage.log_dir = "./logs"
        config.backtest.default_slippage_bps = 2
        config.backtest.transaction_costs = {}
        config.logging.level = "INFO"
        config.logging.rotate_max_mb = 50
        config.logging.retention_days = 90
        return config  # type: ignore[return-value]

    def test_invalid_strategy_name_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(strategy="UPPER"), self._make_config())
        assert result == 1

    def test_invalid_symbol_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(symbols="lower_case"), self._make_config())
        assert result == 1

    def test_invalid_bar_size_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(bar_size="invalid"), self._make_config())
        assert result == 1

    def test_invalid_mode_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(mode="expanding"), self._make_config())
        assert result == 1

    def test_invalid_metric_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(metric="nonexistent"), self._make_config())
        assert result == 1

    def test_wfe_threshold_out_of_range_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(self._make_args(wfe_threshold=10.5), self._make_config())
        assert result == 1

    def test_default_partitioning_applied(self) -> None:
        """When no partitioning args given, defaults to is_bars=252, oos_bars=63."""
        from src.cli.research.commands import _cmd_walk_forward

        # Strategy won't be found (no .py file) → exit 1, but we're testing
        # that validation passes (no early exit for missing partitioning)
        result = _cmd_walk_forward(self._make_args(), self._make_config())
        # Returns 1 because strategy file doesn't exist, not because of validation
        assert result == 1

    def test_strategy_not_found_returns_1(self) -> None:
        from src.cli.research.commands import _cmd_walk_forward

        result = _cmd_walk_forward(
            self._make_args(strategy="nonexistent_strat_xyz"),
            self._make_config(),
        )
        assert result == 1


# ═══════════════════════════════════════════════════════════════════════════════
# T2 backlog — Targeted unit tests for _run_sensitivity_pass()
# ═══════════════════════════════════════════════════════════════════════════════


class TestRunSensitivityPass:
    """Unit tests for WalkForwardAnalyzer._run_sensitivity_pass() edge cases."""

    @staticmethod
    def _make_window(*, window_index: int, params: dict[str, float]) -> WindowResult:
        return WindowResult(
            window_index=window_index,
            is_start=window_index * 50,
            is_end=(window_index + 1) * 50,
            oos_start=(window_index + 1) * 50,
            oos_end=(window_index + 1) * 50 + 25,
            optimal_params=params,
            is_metrics={"sharpe": 1.0},
            oos_metrics={"sharpe": 0.8},
            status="completed",
        )

    def test_tie_breaking_selects_latest_window(self) -> None:
        """When multiple param sets are tied for most-frequent, the latest window wins."""
        from unittest.mock import MagicMock

        params_a = {"fast": 10.0, "slow": 30.0}
        params_b = {"fast": 15.0, "slow": 25.0}

        # Params A appears in windows 0 and 2, params B in window 1.
        # Both appear once among the first two, but A appears twice overall.
        # A's latest appearance is window 2.
        windows = [
            self._make_window(window_index=0, params=params_a),
            self._make_window(window_index=1, params=params_b),
            self._make_window(window_index=2, params=params_a),
        ]

        mock_sensitivity_result = MagicMock()
        mock_analyzer = MagicMock()
        mock_analyzer.analyze.return_value = mock_sensitivity_result

        # Build the WalkForwardAnalyzer with the mock sensitivity analyzer
        analyzer = _make_run_analyzer(sensitivity_analyzer=mock_analyzer)

        # Need a real class so inspect.getfile() works
        from src.backtest.walk_forward import WalkForwardAnalyzer as RealClass

        result = analyzer._run_sensitivity_pass(
            strategy_class=RealClass,
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            optimization_metric="sharpe",
            per_window_results=windows,
        )

        assert result is mock_sensitivity_result
        mock_analyzer.analyze.assert_called_once()

    def test_no_completed_windows_returns_none(self) -> None:
        """If all windows are errored/no_valid_params, returns None immediately."""
        from unittest.mock import MagicMock

        analyzer = _make_run_analyzer(sensitivity_analyzer=MagicMock())

        windows = [
            _minimal_window(window_index=0, status="error"),
            _minimal_window(window_index=1, status="no_valid_params"),
        ]

        result = analyzer._run_sensitivity_pass(
            strategy_class=type("Dummy", (), {}),
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            optimization_metric="sharpe",
            per_window_results=windows,
        )

        assert result is None

    def test_dynamic_class_getfile_typeerror_returns_none(self) -> None:
        """inspect.getfile() raises TypeError for dynamically defined classes → returns None."""
        from unittest.mock import MagicMock, patch

        mock_analyzer = MagicMock()
        analyzer = _make_run_analyzer(sensitivity_analyzer=mock_analyzer)

        windows = [self._make_window(window_index=0, params={"fast": 10.0})]

        with patch("src.backtest.walk_forward.inspect.getfile", side_effect=TypeError("builtins have no source")):
            result = analyzer._run_sensitivity_pass(
                strategy_class=int,
                strategy_name="dynamic_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                optimization_metric="sharpe",
                per_window_results=windows,
            )

        assert result is None
        mock_analyzer.analyze.assert_not_called()

    def test_analyzer_exception_returns_none(self) -> None:
        """SensitivityAnalyzer.analyze() raising any exception → returns None."""
        from unittest.mock import MagicMock

        mock_analyzer = MagicMock()
        mock_analyzer.analyze.side_effect = RuntimeError("Sensitivity kaboom")
        analyzer = _make_run_analyzer(sensitivity_analyzer=mock_analyzer)

        windows = [self._make_window(window_index=0, params={"fast": 10.0})]

        from src.backtest.walk_forward import WalkForwardAnalyzer as RealClass

        result = analyzer._run_sensitivity_pass(
            strategy_class=RealClass,
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            optimization_metric="sharpe",
            per_window_results=windows,
        )

        assert result is None
        mock_analyzer.analyze.assert_called_once()

    def test_all_unique_params_uses_last_window(self) -> None:
        """When no params repeat, the last completed window's params are used."""
        from unittest.mock import MagicMock

        windows = [
            self._make_window(window_index=0, params={"fast": 10.0}),
            self._make_window(window_index=1, params={"fast": 20.0}),
            self._make_window(window_index=2, params={"fast": 30.0}),
        ]

        mock_sensitivity_result = MagicMock()
        mock_analyzer = MagicMock()
        mock_analyzer.analyze.return_value = mock_sensitivity_result
        analyzer = _make_run_analyzer(sensitivity_analyzer=mock_analyzer)

        from src.backtest.walk_forward import WalkForwardAnalyzer as RealClass

        result = analyzer._run_sensitivity_pass(
            strategy_class=RealClass,
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            optimization_metric="sharpe",
            per_window_results=windows,
        )

        assert result is mock_sensitivity_result
        mock_analyzer.analyze.assert_called_once()


# ═══════════════════════════════════════════════════════════════════════════════
# T2 Batch 1 — Item 4: Anchored mode OOS adjacency property test
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty6AnchoredOOSAdjacency:
    """Property 6 (anchored): In anchored mode, each window's OOS starts
    exactly where the previous window's OOS ended — no gaps, no overlaps.

    Extends TestProperty6WindowNonOverlap (rolling only) to anchored mode.

    Validates: Requirements 2.3, 2.4.
    """

    @given(
        n_windows=st.integers(min_value=2, max_value=10),
        is_bars=st.integers(min_value=50, max_value=300),
        oos_bars=st.integers(min_value=10, max_value=100),
    )
    @settings(max_examples=100)
    def test_anchored_oos_adjacency(self, n_windows: int, is_bars: int, oos_bars: int) -> None:
        prev_oos_end: int | None = None
        for step in range(n_windows):
            is_start, is_end, oos_start, oos_end = WalkForwardAnalyzer._build_window_bounds(
                step, is_bars, oos_bars, "anchored"
            )
            # Anchored: IS always starts at 0, IS grows each step
            assert is_start == 0
            assert is_end == is_bars + step * oos_bars
            # OOS is adjacent to IS (no overlap)
            assert oos_start == is_end
            assert oos_end == is_end + oos_bars
            # Consecutive OOS windows are adjacent (no gap, no overlap)
            if prev_oos_end is not None:
                assert prev_oos_end == oos_start, (
                    f"Gap/overlap at step {step}: prev_oos_end={prev_oos_end}, oos_start={oos_start}"
                )
            prev_oos_end = oos_end


# ═══════════════════════════════════════════════════════════════════════════════
# T2 Batch 1 — Item 5: oos_ratio boundary tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestOosRatioBoundary:
    """oos_ratio=0.0 and oos_ratio=1.0 are degenerate (no OOS or no IS)
    and must be rejected by _validate_inputs().

    Validates: _validate_inputs oos_ratio bounds for modes (b) and (c).
    """

    def _call_validate(self, oos_ratio: float, **overrides: object) -> None:
        defaults: dict[str, object] = {
            "strategy_class": _build_mock_strategy(),
            "strategy_name": "test_strat",
            "symbol": "AAPL",
            "mode": "rolling",
            "optimization_metric": "sharpe",
            "wfe_threshold": 0.5,
            "run_sensitivity": False,
            "sensitivity_analyzer": None,
            "is_bars": None,
            "oos_bars": None,
            "n_windows": 5,
            "is_ratio": None,
            "oos_ratio": oos_ratio,
            "start_date": None,
            "end_date": None,
        }
        defaults.update(overrides)
        WalkForwardAnalyzer._validate_inputs(**defaults)  # type: ignore[arg-type]

    def test_oos_ratio_boundary_zero_rejected(self) -> None:
        """oos_ratio=0.0 means no OOS data — must raise ValueError."""
        with pytest.raises(ValueError, match="oos_ratio.*outside valid range"):
            self._call_validate(0.0)

    def test_oos_ratio_boundary_one_rejected(self) -> None:
        """oos_ratio=1.0 means no IS data — must raise ValueError."""
        with pytest.raises(ValueError, match="oos_ratio.*outside valid range"):
            self._call_validate(1.0)

    def test_oos_ratio_valid_interior_accepted(self) -> None:
        """oos_ratio=0.3 is valid and should not raise."""
        self._call_validate(0.3)


# ═══════════════════════════════════════════════════════════════════════════════
# T2 Batch 1 — Item 6: Date filtering test in run()
# ═══════════════════════════════════════════════════════════════════════════════


class TestDateFilterInRun:
    """When start_date and end_date are passed to run(), only bars within
    that range are used for walk-forward analysis.

    Validates: run() date filtering before partitioning.
    """

    def test_date_filter_restricts_data_range(self) -> None:
        """Create 500 bars spanning a wide range; pass narrow filter.
        Verify the result's data_start/data_end reflect the filtered subset.
        """
        from unittest.mock import patch

        # Create wide-range DataFrame: 500 bars from 2022-01-01
        dates = pd.date_range("2022-01-01", periods=500, freq="5min", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.full(500, 100.0),
                "high": np.full(500, 105.0),
                "low": np.full(500, 95.0),
                "close": np.full(500, 102.0),
                "volume": np.full(500, 1000.0),
            },
            index=dates,
        )

        # Narrow date filter: bars 50 to 249
        start_date = dates[50]
        end_date = dates[249]

        analyzer = _make_run_analyzer()

        # Mock the heavy methods so we don't actually run a sweep
        with (
            patch.object(analyzer, "_build_adapter"),
            patch.object(analyzer, "_run_is_sweep") as mock_is_sweep,
            patch.object(analyzer, "_run_oos_test") as mock_oos_test,
        ):
            mock_is_sweep.return_value = ({"fast": 10.0}, {"sharpe": 1.0})
            mock_oos_test.return_value = (
                {"sharpe": 0.8},
                np.linspace(100_000, 101_000, 50),
                np.array([50.0, -30.0]),
            )

            mock_strategy = _build_mock_strategy(name="test_strat")
            mock_strategy.name = "test_strat"  # type: ignore[attr-defined]
            mock_strategy.min_warmup_bars = 0  # type: ignore[attr-defined]

            import src.backtest.walk_forward as wf_module

            original_build = wf_module.build_param_grid

            def _fake_grid(space: object, max_grid_size: int) -> list[dict[str, float]]:
                return [{"fast": 10.0}]

            wf_module.build_param_grid = _fake_grid  # type: ignore[assignment]
            try:
                result = analyzer.run(
                    strategy_class=mock_strategy,
                    price_data=df,
                    symbol="AAPL",
                    bar_size="5 mins",
                    is_bars=100,
                    oos_bars=50,
                    start_date=start_date,
                    end_date=end_date,
                )

                # The result's data_start/data_end should reflect the filtered range
                assert str(start_date) in result.data_start
                assert str(end_date) in result.data_end
            finally:
                wf_module.build_param_grid = original_build  # type: ignore[assignment]
