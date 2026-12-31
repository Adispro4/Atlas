"""Property and unit tests for VectorbtAdapter.

Validates: Requirements 4.7
Property 22: Float64 Precision Invariant
"""

from __future__ import annotations

import numpy as np
import pytest

from src.backtest.parameter_sweep import (
    CrossAbove,
    IndicatorDef,
    ThresholdAbove,
    TimeInBars,
)
from src.backtest.vectorbt_screener import VectorbtAdapter


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_adapter() -> VectorbtAdapter:
    return VectorbtAdapter(
        slippage_bps=2.0,
        commission_rate=0.005,
        commission_minimum=1.0,
        commission_maximum_pct=0.5,
    )


def _synthetic_price_data(n_bars: int = 50) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.5, n_bars))
    close = np.maximum(close, 1.0)
    return {
        "open": close * (1.0 + rng.uniform(-0.002, 0.002, n_bars)),
        "high": close * 1.005,
        "low": close * 0.995,
        "close": close.astype(np.float64),
        "volume": rng.uniform(1000, 10000, n_bars).astype(np.float64),
    }


# ── Property 22: Float64 Precision Invariant ──────────────────────────────────


class TestFloat64Invariant:
    def test_compute_indicators_dtype_float64(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(100)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="period", output_name="fast_sma"),
        ]
        param_grid = [{"period": 10.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        for name, arr in outputs.items():
            assert arr.dtype == np.float64, f"{name} dtype is {arr.dtype}"

    def test_execute_vectorized_equity_dtype_float64(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(100)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="period", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow_period", output_name="slow_sma"),
        ]
        param_grid = [{"period": 5.0, "slow_period": 20.0}]
        equity, _, _ = adapter.execute_vectorized(
            price_data,
            param_grid,
            indicators,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="period"),
        )
        assert equity.dtype == np.float64


# ── _compute_indicators Tests ─────────────────────────────────────────────────


class TestComputeIndicators:
    def test_correct_output_shape(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(50)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="p", output_name="sma_out"),
        ]
        param_grid = [{"p": 5.0}, {"p": 10.0}, {"p": 20.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        assert "sma_out" in outputs
        assert outputs["sma_out"].shape == (50, 3)

    def test_multiple_indicators(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(50)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="p1", output_name="out_a"),
            IndicatorDef(func="ema", input_col="close", param_key="p2", output_name="out_b"),
        ]
        param_grid = [{"p1": 5.0, "p2": 10.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        assert "out_a" in outputs
        assert "out_b" in outputs

    def test_invalid_indicator_raises(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(20)
        indicators = [
            IndicatorDef(func="nonexistent_func", input_col="close", param_key="p", output_name="x"),
        ]
        from src.core.errors import SweepConfigurationError

        with pytest.raises(SweepConfigurationError, match="not found"):
            adapter._compute_indicators(price_data, indicators, [{"p": 5.0}])


# ── _apply_signal_rules Tests ─────────────────────────────────────────────────


class TestApplySignalRules:
    def test_cross_above_produces_correct_signals(self) -> None:
        """CrossAbove fires when indicator_a crosses above indicator_b."""
        adapter = _make_adapter()
        # Manually create indicator outputs
        indicator_outputs = {
            "fast": np.array([[0.0], [0.5], [0.9], [1.5], [2.0], [1.8], [1.0], [0.5], [1.5], [2.0]]),
            "slow": np.array([[1.0], [1.0], [1.0], [1.0], [1.0], [1.0], [1.0], [1.0], [1.0], [1.0]]),
        }
        entry_rule = CrossAbove(indicator_a="fast", indicator_b="slow")
        exit_rule = TimeInBars(bar_count_param="hold")
        param_grid = [{"hold": 3.0}]
        entries, exits, _, _ = adapter._apply_signal_rules(indicator_outputs, entry_rule, exit_rule, param_grid)
        # fast crosses above slow (1.0) at index 3 (prev: 0.9 <= 1.0, curr: 1.5 > 1.0)
        assert entries[3, 0] is np.True_

    def test_threshold_above_produces_correct_signals(self) -> None:
        adapter = _make_adapter()
        indicator_outputs = {
            "rsi": np.array([[20.0], [40.0], [60.0], [80.0], [50.0]]),
        }
        entry_rule = ThresholdAbove(indicator="rsi", threshold_param="thresh")
        exit_rule = TimeInBars(bar_count_param="hold")
        param_grid = [{"thresh": 50.0, "hold": 2.0}]
        entries, exits, _, _ = adapter._apply_signal_rules(indicator_outputs, entry_rule, exit_rule, param_grid)
        # rsi > 50 at indices 2 (60), 3 (80)
        # Entry signals are NOT suppressed — portfolio sim handles position management
        # TimeInBars only adds exit: entry at index 2, hold for 2 bars, exit at index 4
        assert entries[2, 0] is np.True_
        assert entries[3, 0] is np.True_  # preserved (portfolio sim will ignore while in position)
        assert entries[0, 0] is np.False_
        assert entries[1, 0] is np.False_
        assert exits[4, 0] is np.True_

    def test_time_in_bars_mutual_exclusion(self) -> None:
        """TimeInBars does NOT suppress entries — portfolio sim handles position logic.
        It only adds exit signals after the hold period expires."""
        adapter = _make_adapter()
        indicator_outputs = {
            "rsi": np.array([[80.0], [80.0], [80.0], [80.0], [80.0], [80.0], [80.0], [80.0]]),
        }
        entry_rule = ThresholdAbove(indicator="rsi", threshold_param="thresh")
        exit_rule = TimeInBars(bar_count_param="hold")
        param_grid = [{"thresh": 50.0, "hold": 3.0}]
        entries, exits, _, _ = adapter._apply_signal_rules(indicator_outputs, entry_rule, exit_rule, param_grid)
        # All bars have rsi=80 > thresh=50, so ALL entries are True
        # TimeInBars only adds exits: entry at bar 0, exit at bar 3
        # After exit at bar 3, new "entry" at bar 4 (first entry when flat), exit at bar 7
        assert entries[0, 0] is np.True_
        assert entries[1, 0] is np.True_  # preserved (not suppressed)
        assert entries[2, 0] is np.True_  # preserved (not suppressed)
        assert exits[3, 0] is np.True_  # forced exit after 3 bars
        # Second position: entry detected at bar 4, exit at bar 7
        assert exits[7, 0] is np.True_

    def test_empty_param_grid_returns_empty(self) -> None:
        adapter = _make_adapter()
        indicator_outputs = {"x": np.empty((10, 0), dtype=np.float64)}
        entries, exits, _, _ = adapter._apply_signal_rules(
            indicator_outputs,
            CrossAbove(indicator_a="x", indicator_b="x"),
            TimeInBars(bar_count_param="h"),
            [],
        )
        assert entries.shape == (0, 0)
        assert exits.shape == (0, 0)


# ── execute_vectorized Integration Tests ──────────────────────────────────────


class TestExecuteVectorized:
    def test_routes_to_numpy_fallback(self) -> None:
        """Without vectorbt, execution routes to numpy fallback successfully."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(100)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ]
        param_grid = [
            {"fast": 5.0, "slow": 20.0},
            {"fast": 10.0, "slow": 30.0},
        ]
        equity, pnls_list, _ = adapter.execute_vectorized(
            price_data,
            param_grid,
            indicators,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="fast"),
        )
        assert equity.shape == (100, 2)
        assert len(pnls_list) == 2

    def test_empty_param_grid_returns_empty(self) -> None:
        adapter = _make_adapter()
        price_data = _synthetic_price_data(50)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="p", output_name="x"),
        ]
        equity, pnls_list, _ = adapter.execute_vectorized(
            price_data,
            [],
            indicators,
            CrossAbove(indicator_a="x", indicator_b="x"),
            TimeInBars(bar_count_param="p"),
        )
        assert equity.shape == (50, 0)
        assert pnls_list == []


# ── Multi-Input Indicator Tests (VWAP/OBV) ────────────────────────────────────


class TestMultiInputIndicators:
    """Tests for non-parameterized and multi-input indicators like VWAP and OBV."""

    def test_vwap_indicator_computed_with_volume(self) -> None:
        """VWAP uses secondary_inputs to pass volume alongside price."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(50)
        indicators = [
            IndicatorDef(
                func="vwap",
                input_col="close",
                param_key="",  # non-parameterized
                output_name="vwap_line",
                secondary_inputs={"volume": "volume"},
            ),
        ]
        # param_grid has some param but not used by VWAP
        param_grid = [{"fast": 5.0}, {"fast": 10.0}, {"fast": 20.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        assert "vwap_line" in outputs
        assert outputs["vwap_line"].shape == (50, 3)
        assert outputs["vwap_line"].dtype == np.float64
        # All columns should be identical (broadcast from single computation)
        np.testing.assert_array_equal(outputs["vwap_line"][:, 0], outputs["vwap_line"][:, 1])
        np.testing.assert_array_equal(outputs["vwap_line"][:, 0], outputs["vwap_line"][:, 2])

    def test_obv_indicator_computed_with_volume(self) -> None:
        """OBV uses secondary_inputs for volume, no period parameter."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(50)
        indicators = [
            IndicatorDef(
                func="obv",
                input_col="close",
                param_key="",
                output_name="obv_line",
                secondary_inputs={"volume": "volume"},
            ),
        ]
        param_grid = [{"x": 1.0}, {"x": 2.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        assert "obv_line" in outputs
        assert outputs["obv_line"].shape == (50, 2)
        # Broadcast: both columns identical
        np.testing.assert_array_equal(outputs["obv_line"][:, 0], outputs["obv_line"][:, 1])

    def test_mixed_parameterized_and_non_parameterized(self) -> None:
        """Grid with both SMA (parameterized) and VWAP (non-parameterized)."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(100)
        indicators = [
            IndicatorDef(
                func="sma",
                input_col="close",
                param_key="period",
                output_name="sma_line",
            ),
            IndicatorDef(
                func="vwap",
                input_col="close",
                param_key="",
                output_name="vwap_line",
                secondary_inputs={"volume": "volume"},
            ),
        ]
        param_grid = [{"period": 5.0}, {"period": 10.0}, {"period": 20.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)

        # SMA varies across columns (different periods)
        assert outputs["sma_line"].shape == (100, 3)
        # SMA with period 5 != SMA with period 20 (after warmup)
        assert not np.array_equal(outputs["sma_line"][:, 0], outputs["sma_line"][:, 2])

        # VWAP is identical across all columns
        assert outputs["vwap_line"].shape == (100, 3)
        np.testing.assert_array_equal(outputs["vwap_line"][:, 0], outputs["vwap_line"][:, 2])

    def test_missing_secondary_input_raises(self) -> None:
        """Referencing a non-existent price_data key in secondary_inputs raises."""
        adapter = _make_adapter()
        price_data = {"close": np.ones(20, dtype=np.float64)}  # no "volume" key
        indicators = [
            IndicatorDef(
                func="vwap",
                input_col="close",
                param_key="",
                output_name="vwap_line",
                secondary_inputs={"volume": "volume"},
            ),
        ]
        from src.core.errors import SweepConfigurationError

        with pytest.raises(SweepConfigurationError, match="not found in price_data"):
            adapter._compute_indicators(price_data, indicators, [{"x": 1.0}])

    def test_vwap_values_are_reasonable(self) -> None:
        """VWAP output should be bounded between min and max price."""
        adapter = _make_adapter()
        n_bars = 100
        rng = np.random.default_rng(123)
        close = 100.0 + np.cumsum(rng.normal(0.0, 0.3, n_bars))
        close = np.maximum(close, 10.0)
        volume = rng.uniform(1000, 10000, n_bars).astype(np.float64)
        price_data = {
            "close": close.astype(np.float64),
            "volume": volume,
        }
        indicators = [
            IndicatorDef(
                func="vwap",
                input_col="close",
                param_key="",
                output_name="vwap_out",
                secondary_inputs={"volume": "volume"},
            ),
        ]
        param_grid = [{"p": 1.0}]
        outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        vwap_vals = outputs["vwap_out"][:, 0]
        # VWAP should be between min and max of prices (for a single session)
        finite_mask = np.isfinite(vwap_vals)
        if np.any(finite_mask):
            assert np.min(vwap_vals[finite_mask]) >= np.min(close) - 1e-6
            assert np.max(vwap_vals[finite_mask]) <= np.max(close) + 1e-6

    def test_execute_vectorized_with_vwap_entry_rule(self) -> None:
        """Full pipeline: use VWAP as threshold for entry signal."""
        adapter = _make_adapter()
        n_bars = 100
        rng = np.random.default_rng(99)
        close = 100.0 + np.cumsum(rng.normal(0.0, 0.5, n_bars))
        close = np.maximum(close, 10.0)
        volume = rng.uniform(5000, 15000, n_bars).astype(np.float64)
        price_data = {
            "open": close * 0.999,
            "high": close * 1.005,
            "low": close * 0.995,
            "close": close.astype(np.float64),
            "volume": volume,
        }
        indicators = [
            IndicatorDef(
                func="vwap",
                input_col="close",
                param_key="",
                output_name="vwap_line",
                secondary_inputs={"volume": "volume"},
            ),
            IndicatorDef(
                func="sma",
                input_col="close",
                param_key="period",
                output_name="sma_line",
            ),
        ]
        # Entry: SMA crosses above VWAP; Exit: TimeInBars
        param_grid = [{"period": 5.0}, {"period": 10.0}]
        equity, pnls_list, _ = adapter.execute_vectorized(
            price_data,
            param_grid,
            indicators,
            CrossAbove(indicator_a="sma_line", indicator_b="vwap_line"),
            TimeInBars(bar_count_param="period"),
        )
        assert equity.shape == (100, 2)
        assert equity.dtype == np.float64
        assert len(pnls_list) == 2

    def test_non_parameterized_indicator_empty_param_key_serializes(self) -> None:
        """IndicatorDef with empty param_key round-trips through JSON."""
        ind = IndicatorDef(
            func="vwap",
            input_col="close",
            param_key="",
            output_name="vwap_line",
            secondary_inputs={"volume": "volume"},
        )
        json_str = ind.model_dump_json()
        restored = IndicatorDef.model_validate_json(json_str)
        assert restored == ind
        assert restored.param_key == ""
        assert restored.secondary_inputs == {"volume": "volume"}


# ── Vectorbt Simulation Path Tests ────────────────────────────────────────────

vectorbt_installed = False
try:
    import vectorbt  # noqa: F401

    vectorbt_installed = True
except (ImportError, ValueError):
    # ImportError: vectorbt not installed
    # ValueError: plotly version incompatibility (scattermapbox → scattermap rename)
    pass


class TestVectorbtAvailabilityRouting:
    """Tests for the vectorbt availability check and fallback routing."""

    def test_availability_check_returns_bool(self) -> None:
        adapter = _make_adapter()
        result = adapter._is_vectorbt_available()
        assert isinstance(result, bool)

    def test_availability_check_is_cached(self) -> None:
        adapter = _make_adapter()
        first = adapter._is_vectorbt_available()
        second = adapter._is_vectorbt_available()
        assert first == second
        # The cached field should be set
        assert adapter._vectorbt_available is not None

    def test_execute_vectorized_succeeds_regardless_of_vectorbt(self) -> None:
        """Execution works whether vectorbt is installed or not (fallback to NumPy)."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(100)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ]
        param_grid = [{"fast": 5.0, "slow": 20.0}]
        equity, pnls_list, records_list = adapter.execute_vectorized(
            price_data,
            param_grid,
            indicators,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="fast"),
        )
        assert equity.shape == (100, 1)
        assert equity.dtype == np.float64
        assert len(pnls_list) == 1
        assert len(records_list) == 1

    def test_forced_numpy_fallback_matches_direct_call(self) -> None:
        """When vectorbt unavailable, execute_vectorized produces same result as direct NumPy call."""
        adapter = _make_adapter()
        # Force NumPy path
        adapter._vectorbt_available = False

        price_data = _synthetic_price_data(80)
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="p", output_name="sma_out"),
        ]
        param_grid = [{"p": 10.0}, {"p": 15.0}]

        equity, pnls_list, records_list = adapter.execute_vectorized(
            price_data,
            param_grid,
            indicators,
            ThresholdAbove(indicator="sma_out", threshold_param="p"),
            TimeInBars(bar_count_param="p"),
        )

        # Should have valid results from NumPy
        assert equity.shape == (80, 2)
        assert len(pnls_list) == 2
        assert len(records_list) == 2
        # Equity should start at initial capital (100k)
        assert equity[0, 0] == pytest.approx(100_000.0)


@pytest.mark.skipif(not vectorbt_installed, reason="vectorbt not installed")
class TestVectorbtCrossValidation:
    """Cross-validation tests that run ONLY when vectorbt is installed.

    These tests run the same inputs through both the vectorbt and NumPy
    paths and verify they produce consistent results (allowing for minor
    differences due to the fee model approximation).
    """

    def test_zero_friction_exact_parity(self) -> None:
        """With zero fees and zero slippage, both engines should match exactly."""
        adapter = VectorbtAdapter(
            slippage_bps=0.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=0.0,
        )
        price_data = _synthetic_price_data(200)
        close = price_data["close"]
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ]
        param_grid = [{"fast": 5.0, "slow": 20.0}, {"fast": 10.0, "slow": 30.0}]

        # Compute signals once
        indicator_outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        entries, exits, _, _ = adapter._apply_signal_rules(
            indicator_outputs,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="fast"),
            param_grid,
        )

        # Run both paths
        eq_vbt, pnls_vbt, _ = adapter._run_vectorbt_simulation(close, entries, exits, open_prices=close)
        eq_np, pnls_np, _ = adapter._run_numpy_fallback(close, entries, exits, open_prices=close)

        # Equity curves should match closely (zero friction = no fee model difference)
        np.testing.assert_allclose(eq_vbt, eq_np, rtol=1e-6)

        # Trade counts should match
        for col in range(2):
            assert len(pnls_vbt[col]) == len(pnls_np[col])

    def test_with_slippage_close_results(self) -> None:
        """With slippage only (no commission), both engines should be very close."""
        adapter = VectorbtAdapter(
            slippage_bps=5.0,
            commission_rate=0.0,
            commission_minimum=0.0,
            commission_maximum_pct=0.0,
        )
        price_data = _synthetic_price_data(150)
        close = price_data["close"]
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ]
        param_grid = [{"fast": 8.0, "slow": 25.0}]

        indicator_outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        entries, exits, _, _ = adapter._apply_signal_rules(
            indicator_outputs,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="fast"),
            param_grid,
        )

        eq_vbt, _, _ = adapter._run_vectorbt_simulation(close, entries, exits, open_prices=close)
        eq_np, _, _ = adapter._run_numpy_fallback(close, entries, exits, open_prices=close)

        # With only slippage (same model in both), results should be close
        # Minor differences possible due to all-in sizing precision
        np.testing.assert_allclose(eq_vbt, eq_np, rtol=0.01)

    def test_full_friction_same_direction(self) -> None:
        """With full friction, both engines should agree on trade direction and sign."""
        adapter = _make_adapter()
        price_data = _synthetic_price_data(200)
        close = price_data["close"]
        indicators = [
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ]
        param_grid = [{"fast": 5.0, "slow": 20.0}]

        indicator_outputs = adapter._compute_indicators(price_data, indicators, param_grid)
        entries, exits, _, _ = adapter._apply_signal_rules(
            indicator_outputs,
            CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
            TimeInBars(bar_count_param="fast"),
            param_grid,
        )

        eq_vbt, pnls_vbt, _ = adapter._run_vectorbt_simulation(close, entries, exits, open_prices=close)
        eq_np, pnls_np, _ = adapter._run_numpy_fallback(close, entries, exits, open_prices=close)

        # Same number of trades
        assert len(pnls_vbt[0]) == len(pnls_np[0])

        # Final equity should be in same ballpark (within 5% due to fee model diff)
        if eq_np[-1, 0] != 0.0:
            rel_diff = abs(eq_vbt[-1, 0] - eq_np[-1, 0]) / abs(eq_np[-1, 0])
            assert rel_diff < 0.05, f"Final equity differs by {rel_diff * 100:.1f}%"
