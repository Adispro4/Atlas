"""Property tests for all metric functions.

Validates: Requirements 5.4, 5.5, 5.6, 5.7, 5.8, 5.9
Property 8: Metric Computation Parity — each metric matches reference formula.
"""

from __future__ import annotations

import math

import numpy as np
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.metrics import (
    METRIC_REGISTRY,
    TRADING_DAYS_PER_YEAR,
    MetricsCalculator,
    calmar_ratio,
    max_drawdown,
    profit_factor,
    sharpe_ratio,
    sortino_ratio,
    win_rate,
)


# ── Sharpe Ratio Tests ────────────────────────────────────────────────────────


class TestSharpeRatio:
    def test_monotonically_increasing_positive_sharpe(self) -> None:
        equity = np.linspace(100.0, 200.0, 100)
        result = sharpe_ratio(equity, None)
        assert result > 0

    def test_monotonically_decreasing_negative_sharpe(self) -> None:
        equity = np.linspace(200.0, 100.0, 100)
        result = sharpe_ratio(equity, None)
        assert result < 0

    def test_constant_equity_returns_nan(self) -> None:
        equity = np.full(50, 100.0)
        result = sharpe_ratio(equity, None)
        assert math.isnan(result)

    def test_single_point_returns_nan(self) -> None:
        equity = np.array([100.0])
        result = sharpe_ratio(equity, None)
        assert math.isnan(result)

    def test_empty_returns_nan(self) -> None:
        equity = np.array([], dtype=np.float64)
        result = sharpe_ratio(equity, None)
        assert math.isnan(result)

    def test_annualization_factor(self) -> None:
        """Verify sqrt(252) annualization is applied."""
        rng = np.random.default_rng(42)
        equity = 100.0 + np.cumsum(rng.normal(0.001, 0.01, 100))
        returns = np.diff(equity) / equity[:-1]
        expected = float(np.mean(returns) / np.std(returns, ddof=1) * np.sqrt(TRADING_DAYS_PER_YEAR))
        actual = sharpe_ratio(equity, None)
        assert math.isclose(actual, expected, rel_tol=1e-10)

    @given(
        n=st.integers(min_value=10, max_value=200),
        seed=st.integers(min_value=0, max_value=10000),
    )
    @settings(max_examples=50)
    def test_property_increasing_equity_positive_sharpe(self, n: int, seed: int) -> None:
        """For any monotonically increasing equity, sharpe > 0."""
        rng = np.random.default_rng(seed)
        increments = rng.uniform(0.01, 1.0, n)
        equity = 100.0 + np.cumsum(increments)
        result = sharpe_ratio(equity, None)
        assert result > 0


# ── Sortino Ratio Tests ───────────────────────────────────────────────────────


class TestSortinoRatio:
    def test_no_downside_returns_nan(self) -> None:
        """If all returns are positive, downside std is zero → NaN."""
        equity = np.linspace(100.0, 200.0, 50)
        result = sortino_ratio(equity, None)
        assert math.isnan(result)

    def test_mixed_returns_finite(self) -> None:
        rng = np.random.default_rng(42)
        equity = 100.0 + np.cumsum(rng.normal(0.0, 1.0, 100))
        equity = np.maximum(equity, 1.0)  # keep positive
        result = sortino_ratio(equity, None)
        assert math.isfinite(result)

    def test_single_point_returns_nan(self) -> None:
        result = sortino_ratio(np.array([100.0]), None)
        assert math.isnan(result)


# ── Max Drawdown Tests ────────────────────────────────────────────────────────


class TestMaxDrawdown:
    def test_monotonically_increasing_zero_drawdown(self) -> None:
        equity = np.linspace(100.0, 200.0, 50)
        result = max_drawdown(equity, None)
        assert result == 0.0

    def test_single_drop_correct_drawdown(self) -> None:
        equity = np.array([100.0, 80.0, 90.0])
        result = max_drawdown(equity, None)
        assert math.isclose(result, -0.20, rel_tol=1e-10)

    def test_empty_returns_nan(self) -> None:
        result = max_drawdown(np.array([], dtype=np.float64), None)
        assert math.isnan(result)

    @given(
        n=st.integers(min_value=2, max_value=200),
        seed=st.integers(min_value=0, max_value=10000),
    )
    @settings(max_examples=100)
    def test_property_drawdown_always_non_positive(self, n: int, seed: int) -> None:
        """For any equity curve, max_drawdown <= 0."""
        rng = np.random.default_rng(seed)
        equity = 100.0 + np.cumsum(rng.normal(0.0, 1.0, n))
        equity = np.maximum(equity, 0.01)  # keep positive
        result = max_drawdown(equity, None)
        assert result <= 0.0


# ── Calmar Ratio Tests ────────────────────────────────────────────────────────


class TestCalmarRatio:
    def test_no_drawdown_returns_nan(self) -> None:
        equity = np.linspace(100.0, 200.0, 50)
        result = calmar_ratio(equity, None)
        assert math.isnan(result)

    def test_positive_return_with_drawdown(self) -> None:
        equity = np.array([100.0, 80.0, 120.0, 150.0])
        result = calmar_ratio(equity, None)
        assert result > 0

    def test_single_point_returns_nan(self) -> None:
        result = calmar_ratio(np.array([100.0]), None)
        assert math.isnan(result)


# ── Win Rate Tests ────────────────────────────────────────────────────────────


class TestWinRate:
    def test_all_winners(self) -> None:
        pnls = np.array([10.0, 20.0, 5.0, 15.0])
        result = win_rate(np.array([100.0]), pnls)
        assert result == 1.0

    def test_all_losers(self) -> None:
        pnls = np.array([-10.0, -20.0, -5.0])
        result = win_rate(np.array([100.0]), pnls)
        assert result == 0.0

    def test_mixed(self) -> None:
        pnls = np.array([10.0, -5.0, 20.0, -3.0])
        result = win_rate(np.array([100.0]), pnls)
        assert math.isclose(result, 0.5)

    def test_no_trades_returns_nan(self) -> None:
        result = win_rate(np.array([100.0]), np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_none_pnls_returns_nan(self) -> None:
        result = win_rate(np.array([100.0]), None)
        assert math.isnan(result)

    @given(
        n=st.integers(min_value=1, max_value=100),
    )
    @settings(max_examples=50)
    def test_property_all_positive_pnls_win_rate_one(self, n: int) -> None:
        pnls = np.full(n, 10.0, dtype=np.float64)
        result = win_rate(np.array([100.0]), pnls)
        assert result == 1.0


# ── Profit Factor Tests ───────────────────────────────────────────────────────


class TestProfitFactor:
    def test_equal_profits_and_losses(self) -> None:
        pnls = np.array([10.0, -10.0])
        result = profit_factor(np.array([100.0]), pnls)
        assert math.isclose(result, 1.0)

    def test_no_losses_returns_nan(self) -> None:
        pnls = np.array([10.0, 20.0, 5.0])
        result = profit_factor(np.array([100.0]), pnls)
        assert math.isnan(result)

    def test_no_trades_returns_nan(self) -> None:
        result = profit_factor(np.array([100.0]), np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_none_pnls_returns_nan(self) -> None:
        result = profit_factor(np.array([100.0]), None)
        assert math.isnan(result)

    def test_all_negative_zero_profits(self) -> None:
        pnls = np.array([-10.0, -5.0, -20.0])
        result = profit_factor(np.array([100.0]), pnls)
        # gross_profits = 0, gross_losses < 0 → 0 / abs(losses) = 0? No.
        # Actually gross_profits = sum of positive values = 0
        # So 0 / abs(losses) = 0.0
        assert result == 0.0

    def test_two_to_one_ratio(self) -> None:
        pnls = np.array([20.0, -10.0])
        result = profit_factor(np.array([100.0]), pnls)
        assert math.isclose(result, 2.0)


# ── MetricsCalculator Tests ──────────────────────────────────────────────────


class TestMetricsCalculator:
    def test_compute_all_returns_six_keys(self) -> None:
        calc = MetricsCalculator()
        rng = np.random.default_rng(42)
        equity = 100.0 + np.cumsum(rng.normal(0.0, 1.0, 50))
        equity = np.maximum(equity, 1.0)
        pnls = rng.normal(0.5, 2.0, 10)
        result = calc.compute_all(equity, pnls)
        # Must contain all registry metrics PLUS computed extras
        assert set(METRIC_REGISTRY.keys()).issubset(set(result.keys()))
        # Extra computed metrics
        assert "start_equity" in result
        assert "end_equity" in result
        assert "num_winners" in result
        assert "num_losers" in result
        assert "avg_drawdown_duration" in result

    def test_all_values_are_float(self) -> None:
        calc = MetricsCalculator()
        equity = np.linspace(100.0, 150.0, 50)
        result = calc.compute_all(equity, None)
        for value in result.values():
            assert isinstance(value, float)

    def test_registry_has_correct_entry_count(self) -> None:
        assert len(METRIC_REGISTRY) == 20

    def test_registry_keys_match_calculator_output(self) -> None:
        calc = MetricsCalculator()
        equity = np.linspace(100.0, 150.0, 50)
        result = calc.compute_all(equity, None)
        # All registry keys present in output (output has extras too)
        assert set(METRIC_REGISTRY.keys()).issubset(set(result.keys()))


# ── Annualization Scaling Across Bar Sizes (QA Gap Fix) ───────────────────────


class TestAnnualizationScaling:
    """Verify that metrics scale correctly when bar_duration_minutes changes."""

    def test_sharpe_scales_with_bar_size(self) -> None:
        """5-min bars produce higher annualized Sharpe than daily bars for same equity curve.

        Sharpe = mean/std * sqrt(bars_per_year).
        For 5-min: bars_per_year = (390/5)*252 = 19656, sqrt ≈ 140.2
        For daily: bars_per_year = 252, sqrt ≈ 15.87
        Ratio should be sqrt(19656/252) = sqrt(78) ≈ 8.83
        """
        rng = np.random.default_rng(42)
        equity = 100.0 + np.cumsum(rng.normal(0.001, 0.01, 200))
        equity = np.maximum(equity, 1.0)
        pnls = rng.normal(0.5, 2.0, 10)

        calc = MetricsCalculator()
        result_5min = calc.compute_all(equity, pnls, bar_duration_minutes=5.0)
        result_daily = calc.compute_all(equity, pnls, bar_duration_minutes=390.0)

        sharpe_5min = result_5min["sharpe"]
        sharpe_daily = result_daily["sharpe"]

        # Both should be finite for this input
        assert math.isfinite(sharpe_5min)
        assert math.isfinite(sharpe_daily)

        # 5-min Sharpe should be ~sqrt(78) ≈ 8.83x the daily Sharpe
        expected_ratio = math.sqrt(78)
        actual_ratio = sharpe_5min / sharpe_daily
        assert math.isclose(actual_ratio, expected_ratio, rel_tol=1e-6)

    def test_cagr_scales_with_bar_size(self) -> None:
        """CAGR uses (final/initial)^(bars_per_year/n_bars) - 1.

        Same equity curve interpreted as 5-min vs. daily should give
        vastly different annualized returns.
        """
        equity = np.linspace(100.0, 110.0, 100)  # 10% total return over 100 bars
        calc = MetricsCalculator()

        result_5min = calc.compute_all(equity, None, bar_duration_minutes=5.0)
        result_daily = calc.compute_all(equity, None, bar_duration_minutes=390.0)

        cagr_5min = result_5min["cagr"]
        cagr_daily = result_daily["cagr"]

        # 100 bars of 5-min = 500 minutes ≈ 1.28 trading days
        # 100 bars of daily = 100 trading days
        # 5-min CAGR should be much larger (compounding over shorter period)
        assert math.isfinite(cagr_5min)
        assert math.isfinite(cagr_daily)
        assert cagr_5min > cagr_daily

    def test_sortino_scales_with_bar_size(self) -> None:
        """Sortino ratio scales by sqrt(bars_per_year), same as Sharpe but with downside std."""
        rng = np.random.default_rng(99)
        equity = 100.0 + np.cumsum(rng.normal(0.0, 0.02, 200))
        equity = np.maximum(equity, 1.0)

        calc = MetricsCalculator()
        result_5min = calc.compute_all(equity, None, bar_duration_minutes=5.0)
        result_daily = calc.compute_all(equity, None, bar_duration_minutes=390.0)

        sortino_5min = result_5min["sortino"]
        sortino_daily = result_daily["sortino"]

        if math.isfinite(sortino_5min) and math.isfinite(sortino_daily) and sortino_daily != 0.0:
            expected_ratio = math.sqrt(78)
            actual_ratio = sortino_5min / sortino_daily
            assert math.isclose(actual_ratio, expected_ratio, rel_tol=1e-6)

    def test_return_volatility_scales_with_bar_size(self) -> None:
        """Annualized vol = per-bar std * sqrt(bars_per_year)."""
        rng = np.random.default_rng(77)
        equity = 100.0 + np.cumsum(rng.normal(0.001, 0.01, 200))
        equity = np.maximum(equity, 1.0)

        calc = MetricsCalculator()
        result_5min = calc.compute_all(equity, None, bar_duration_minutes=5.0)
        result_daily = calc.compute_all(equity, None, bar_duration_minutes=390.0)

        vol_5min = result_5min["return_volatility"]
        vol_daily = result_daily["return_volatility"]

        assert math.isfinite(vol_5min)
        assert math.isfinite(vol_daily)

        # Vol scales by sqrt(bars_per_year): ratio should be sqrt(19656)/sqrt(252) = sqrt(78)
        expected_ratio = math.sqrt(78)
        actual_ratio = vol_5min / vol_daily
        assert math.isclose(actual_ratio, expected_ratio, rel_tol=1e-6)

    def test_max_drawdown_duration_converts_to_hours(self) -> None:
        """Max drawdown duration should be in hours, scaled by bar_duration_minutes."""
        # Equity with a clear 9-bar drawdown (bar 0=peak, bars 1-9 underwater, bar 10=recovery)
        equity = np.array([100.0, 99.0, 98.0, 97.0, 96.0, 95.0, 94.0, 93.0, 92.0, 91.0, 100.0])
        calc = MetricsCalculator()

        result_5min = calc.compute_all(equity, None, bar_duration_minutes=5.0)
        result_60min = calc.compute_all(equity, None, bar_duration_minutes=60.0)

        # 9 bars in drawdown: 5-min → 9 * 5/60 = 0.75 hours; 60-min → 9 * 60/60 = 9 hours
        dd_dur_5min = result_5min["max_drawdown_duration"]
        dd_dur_60min = result_60min["max_drawdown_duration"]

        assert math.isclose(dd_dur_5min, 9 * 5.0 / 60.0, rel_tol=1e-10)
        assert math.isclose(dd_dur_60min, 9 * 60.0 / 60.0, rel_tol=1e-10)
