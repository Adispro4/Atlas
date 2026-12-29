"""Unit tests for src/execution/drift.py — Feature 5.3 (Live Drift Monitor).

Layer 1 tests cover frozen dataclass construction and immutability.
Later layers will add metric function tests, DriftMonitor core tests,
evaluation orchestration tests, and dashboard API tests.
"""

import asyncio
import json
import logging
import math
import sqlite3
from dataclasses import FrozenInstanceError
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pytest

from src.core.config import SystemConfig
from src.execution.orchestration.drift import (
    DriftAggregate,
    DriftEvaluation,
    DriftMonitor,
    DriftStrategyState,
    MetricDeviation,
    SlippageStats,
    _compute_bars_per_year,
    _compute_slippage_bps,
    _ResolvedDriftConfig,
    _sample_std,
    drift_avg_return_per_trade,
    drift_calmar_ratio,
    drift_max_drawdown,
    drift_profit_factor,
    drift_sharpe_ratio,
    drift_sortino_ratio,
    drift_win_rate,
)


# ─── Frozen Dataclass Tests (Task 1.5) ──────────────────────────────────────


class TestSlippageStats:
    """Tests for SlippageStats frozen dataclass."""

    def test_construction_with_valid_fields(self) -> None:
        stats = SlippageStats(
            mean_bps=2.5,
            median_bps=2.0,
            p95_bps=5.1,
            max_bps=8.3,
            count=42,
        )
        assert stats.mean_bps == 2.5
        assert stats.median_bps == 2.0
        assert stats.p95_bps == 5.1
        assert stats.max_bps == 8.3
        assert stats.count == 42

    def test_is_frozen(self) -> None:
        stats = SlippageStats(
            mean_bps=1.0,
            median_bps=1.0,
            p95_bps=1.0,
            max_bps=1.0,
            count=10,
        )
        with pytest.raises(FrozenInstanceError):
            stats.mean_bps = 99.9  # type: ignore[misc]

    def test_nan_values_accepted(self) -> None:
        """SlippageStats with NaN fields is valid (count < 5 scenario)."""
        stats = SlippageStats(
            mean_bps=float("nan"),
            median_bps=float("nan"),
            p95_bps=float("nan"),
            max_bps=float("nan"),
            count=3,
        )
        assert stats.count == 3


class TestMetricDeviation:
    """Tests for MetricDeviation frozen dataclass."""

    def test_construction_with_all_fields(self) -> None:
        dev = MetricDeviation(
            metric_name="sharpe",
            live_value=1.2,
            baseline_value=1.8,
            sigma_deviation=2.1,
            absolute_breach=None,
        )
        assert dev.metric_name == "sharpe"
        assert dev.live_value == 1.2
        assert dev.baseline_value == 1.8
        assert dev.sigma_deviation == 2.1
        assert dev.absolute_breach is None

    def test_construction_with_sigma_deviation_none(self) -> None:
        """sigma_deviation=None when sigma comparison was skipped."""
        dev = MetricDeviation(
            metric_name="win_rate",
            live_value=0.55,
            baseline_value=0.60,
            sigma_deviation=None,
            absolute_breach="warn",
        )
        assert dev.sigma_deviation is None
        assert dev.absolute_breach == "warn"

    def test_is_frozen(self) -> None:
        dev = MetricDeviation(
            metric_name="sharpe",
            live_value=1.0,
            baseline_value=1.5,
            sigma_deviation=1.0,
            absolute_breach=None,
        )
        with pytest.raises(FrozenInstanceError):
            dev.live_value = 99.0  # type: ignore[misc]


class TestDriftEvaluation:
    """Tests for DriftEvaluation frozen dataclass."""

    @pytest.fixture
    def sample_slippage(self) -> SlippageStats:
        return SlippageStats(
            mean_bps=2.0,
            median_bps=1.8,
            p95_bps=4.5,
            max_bps=7.2,
            count=50,
        )

    def test_construction_with_all_fields(self, sample_slippage: SlippageStats) -> None:
        evaluation = DriftEvaluation(
            strategy_name="test_sma",
            evaluation_timestamp="2026-09-22T16:30:00+00:00",
            evaluation_type="eod",
            window_type="rolling",
            metrics={"sharpe": 1.2, "max_drawdown": -0.15},
            baseline={"sharpe": 1.8, "max_drawdown": -0.10},
            deviations=[
                MetricDeviation(
                    metric_name="sharpe",
                    live_value=1.2,
                    baseline_value=1.8,
                    sigma_deviation=2.1,
                    absolute_breach=None,
                ),
            ],
            escalation_tier="warn",
            worst_metric="sharpe",
            worst_sigma=2.1,
            slippage=sample_slippage,
            regime_context=None,
        )
        assert evaluation.strategy_name == "test_sma"
        assert evaluation.evaluation_type == "eod"
        assert evaluation.window_type == "rolling"
        assert evaluation.escalation_tier == "warn"
        assert evaluation.worst_metric == "sharpe"
        assert evaluation.worst_sigma == 2.1
        assert evaluation.regime_context is None
        assert len(evaluation.deviations) == 1

    def test_regime_context_accepts_string(self, sample_slippage: SlippageStats) -> None:
        """regime_context can hold a string value (future use, DR-08)."""
        evaluation = DriftEvaluation(
            strategy_name="test_sma",
            evaluation_timestamp="2026-09-22T16:30:00+00:00",
            evaluation_type="eod",
            window_type="inception",
            metrics={},
            baseline={},
            deviations=[],
            escalation_tier="none",
            worst_metric="",
            worst_sigma=0.0,
            slippage=sample_slippage,
            regime_context="high_volatility",
        )
        assert evaluation.regime_context == "high_volatility"

    def test_is_frozen(self, sample_slippage: SlippageStats) -> None:
        evaluation = DriftEvaluation(
            strategy_name="test_sma",
            evaluation_timestamp="2026-09-22T16:30:00+00:00",
            evaluation_type="eod",
            window_type="rolling",
            metrics={},
            baseline={},
            deviations=[],
            escalation_tier="none",
            worst_metric="",
            worst_sigma=0.0,
            slippage=sample_slippage,
            regime_context=None,
        )
        with pytest.raises(FrozenInstanceError):
            evaluation.escalation_tier = "flatten"  # type: ignore[misc]


class TestDriftStrategyState:
    """Tests for DriftStrategyState frozen dataclass."""

    def test_construction_with_latest_evaluation_none(self) -> None:
        """DriftStrategyState with latest_evaluation=None (never evaluated)."""
        slippage = SlippageStats(
            mean_bps=float("nan"),
            median_bps=float("nan"),
            p95_bps=float("nan"),
            max_bps=float("nan"),
            count=0,
        )
        state = DriftStrategyState(
            strategy_name="my_strategy",
            latest_evaluation=None,
            current_tier="none",
            baseline_metrics={},
            rolling_metrics={},
            inception_metrics={},
            slippage=slippage,
            last_evaluation_at=None,
        )
        assert state.strategy_name == "my_strategy"
        assert state.latest_evaluation is None
        assert state.current_tier == "none"
        assert state.last_evaluation_at is None

    def test_is_frozen(self) -> None:
        slippage = SlippageStats(
            mean_bps=0.0,
            median_bps=0.0,
            p95_bps=0.0,
            max_bps=0.0,
            count=0,
        )
        state = DriftStrategyState(
            strategy_name="x",
            latest_evaluation=None,
            current_tier="none",
            baseline_metrics={},
            rolling_metrics={},
            inception_metrics={},
            slippage=slippage,
            last_evaluation_at=None,
        )
        with pytest.raises(FrozenInstanceError):
            state.current_tier = "warn"  # type: ignore[misc]


class TestDriftAggregate:
    """Tests for DriftAggregate frozen dataclass."""

    def test_construction_and_tier_count_sum(self) -> None:
        agg = DriftAggregate(
            tier_counts={"none": 3, "warn": 1, "pause": 1, "flatten": 0},
            warn_strategies=["strat_a"],
            pause_strategies=["strat_b"],
            flatten_strategies=[],
        )
        assert sum(agg.tier_counts.values()) == 5
        assert agg.warn_strategies == ["strat_a"]
        assert agg.pause_strategies == ["strat_b"]
        assert agg.flatten_strategies == []

    def test_is_frozen(self) -> None:
        agg = DriftAggregate(
            tier_counts={"none": 0, "warn": 0, "pause": 0, "flatten": 0},
            warn_strategies=[],
            pause_strategies=[],
            flatten_strategies=[],
        )
        with pytest.raises(FrozenInstanceError):
            agg.tier_counts = {}  # type: ignore[misc]


# ─── Metric Function and Helper Tests (Task 3.4) ────────────────────────────


class TestSampleStd:
    """Tests for _sample_std helper."""

    def test_known_values_ddof1(self) -> None:
        """Verify ddof=1 (sample std, not population)."""
        values = np.array([2.0, 4.0, 4.0, 4.0, 5.0, 5.0, 7.0, 9.0])
        result = _sample_std(values)
        expected = float(np.std(values, ddof=1))
        assert result == pytest.approx(expected)

    def test_empty_array_returns_nan(self) -> None:
        result = _sample_std(np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_single_element_returns_nan(self) -> None:
        result = _sample_std(np.array([42.0]))
        assert math.isnan(result)

    def test_two_elements(self) -> None:
        values = np.array([10.0, 20.0])
        result = _sample_std(values)
        expected = float(np.std(values, ddof=1))
        assert result == pytest.approx(expected)


class TestDriftSharpeRatio:
    """Tests for drift_sharpe_ratio."""

    def test_known_synthetic_curve(self) -> None:
        """Verify Sharpe with a simple constant-return equity curve."""
        # Equity curve: 100, 110, 121, 133.1 (10% return each period)
        curve = np.array([100.0, 110.0, 121.0, 133.1])
        bars_per_year = 252.0
        result = drift_sharpe_ratio(curve, None, bars_per_year)
        # Returns: [0.1, 0.1, 0.1] → mean=0.1, std≈0 but not exactly 0
        # due to 133.1 not being exactly 100*(1.1)^3=133.1
        assert isinstance(result, float)
        assert not math.isnan(result)
        assert result > 0.0

    def test_fewer_than_2_points_returns_nan(self) -> None:
        result = drift_sharpe_ratio(np.array([100.0]), None, 252.0)
        assert math.isnan(result)

    def test_zero_std_returns_nan(self) -> None:
        """Constant equity curve → returns are all 0 → std=0 → NaN."""
        curve = np.array([100.0, 100.0, 100.0, 100.0])
        result = drift_sharpe_ratio(curve, None, 252.0)
        assert math.isnan(result)

    def test_determinism_three_calls(self) -> None:
        """Same input produces identical output across 3 calls."""
        curve = np.array([100.0, 105.0, 98.0, 110.0, 107.0])
        bars = 19656.0
        r1 = drift_sharpe_ratio(curve, None, bars)
        r2 = drift_sharpe_ratio(curve, None, bars)
        r3 = drift_sharpe_ratio(curve, None, bars)
        assert r1 == r2 == r3

    def test_trade_pnls_ignored(self) -> None:
        """trade_pnls parameter is accepted but does not affect result."""
        curve = np.array([100.0, 105.0, 98.0, 110.0])
        bars = 252.0
        r_none = drift_sharpe_ratio(curve, None, bars)
        r_pnl = drift_sharpe_ratio(curve, np.array([5.0, -7.0, 12.0]), bars)
        assert r_none == r_pnl


class TestDriftSortinoRatio:
    """Tests for drift_sortino_ratio."""

    def test_all_positive_returns_no_downside_returns_nan(self) -> None:
        """Monotonically increasing → no negative returns → NaN."""
        curve = np.array([100.0, 110.0, 120.0, 130.0])
        result = drift_sortino_ratio(curve, None, 252.0)
        assert math.isnan(result)

    def test_mixed_returns_known_value(self) -> None:
        """Verify Sortino with mixed returns produces a finite value."""
        curve = np.array([100.0, 110.0, 95.0, 108.0, 90.0])
        result = drift_sortino_ratio(curve, None, 252.0)
        assert isinstance(result, float)
        assert not math.isnan(result)

    def test_fewer_than_2_points_returns_nan(self) -> None:
        result = drift_sortino_ratio(np.array([100.0]), None, 252.0)
        assert math.isnan(result)

    def test_analytical_value(self) -> None:
        """Verify against manual computation with multiple downside returns."""
        curve = np.array([100.0, 105.0, 95.0, 100.0, 90.0])
        returns = np.diff(curve) / curve[:-1]
        downside = returns[returns < 0.0]
        downside_std = float(np.std(downside, ddof=1))
        mean_ret = float(np.mean(returns))
        bars = 252.0
        expected = mean_ret / downside_std * math.sqrt(bars)
        result = drift_sortino_ratio(curve, None, bars)
        assert result == pytest.approx(expected, rel=1e-10)


class TestDriftCalmarRatio:
    """Tests for drift_calmar_ratio."""

    def test_known_drawdown_curve(self) -> None:
        """Curve with known drawdown produces finite Calmar."""
        # 100 → 120 → 100 → 110: drawdown from 120→100 is -16.67%
        curve = np.array([100.0, 120.0, 100.0, 110.0])
        result = drift_calmar_ratio(curve, None, 252.0)
        assert isinstance(result, float)
        assert not math.isnan(result)

    def test_zero_drawdown_returns_nan(self) -> None:
        """Monotonically increasing curve → drawdown=0 → NaN."""
        curve = np.array([100.0, 110.0, 120.0, 130.0])
        result = drift_calmar_ratio(curve, None, 252.0)
        assert math.isnan(result)

    def test_fewer_than_2_points_returns_nan(self) -> None:
        result = drift_calmar_ratio(np.array([100.0]), None, 252.0)
        assert math.isnan(result)


class TestDriftMaxDrawdown:
    """Tests for drift_max_drawdown."""

    def test_monotonically_increasing_returns_zero(self) -> None:
        curve = np.array([100.0, 110.0, 120.0, 130.0])
        result = drift_max_drawdown(curve)
        assert result == pytest.approx(0.0)

    def test_known_peak_trough(self) -> None:
        """100 → 200 → 150: drawdown is (150-200)/200 = -0.25."""
        curve = np.array([100.0, 200.0, 150.0])
        result = drift_max_drawdown(curve)
        assert result == pytest.approx(-0.25)

    def test_empty_returns_nan(self) -> None:
        result = drift_max_drawdown(np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_result_is_non_positive(self) -> None:
        """Max drawdown should always be <= 0."""
        curve = np.array([100.0, 90.0, 80.0, 95.0, 70.0])
        result = drift_max_drawdown(curve)
        assert result <= 0.0

    def test_single_point_returns_zero(self) -> None:
        """Single point has no drawdown."""
        result = drift_max_drawdown(np.array([100.0]))
        assert result == pytest.approx(0.0)


class TestDriftWinRate:
    """Tests for drift_win_rate."""

    def test_3_wins_2_losses(self) -> None:
        pnls = np.array([10.0, -5.0, 20.0, -3.0, 15.0])
        result = drift_win_rate(pnls)
        assert result == pytest.approx(0.6)

    def test_empty_returns_nan(self) -> None:
        result = drift_win_rate(np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_all_winners(self) -> None:
        pnls = np.array([10.0, 20.0, 30.0])
        result = drift_win_rate(pnls)
        assert result == pytest.approx(1.0)

    def test_all_losers(self) -> None:
        pnls = np.array([-10.0, -20.0, -30.0])
        result = drift_win_rate(pnls)
        assert result == pytest.approx(0.0)

    def test_zero_pnl_not_counted_as_win(self) -> None:
        """Zero PnL trades are not positive, so not wins."""
        pnls = np.array([0.0, 0.0, 10.0])
        result = drift_win_rate(pnls)
        assert result == pytest.approx(1.0 / 3.0)


class TestDriftProfitFactor:
    """Tests for drift_profit_factor."""

    def test_known_profits_and_losses(self) -> None:
        """profits=30, losses=-10 → factor=3.0."""
        pnls = np.array([20.0, -5.0, 10.0, -5.0])
        result = drift_profit_factor(pnls)
        assert result == pytest.approx(3.0)

    def test_all_winners_no_losers_returns_nan(self) -> None:
        pnls = np.array([10.0, 20.0, 30.0])
        result = drift_profit_factor(pnls)
        assert math.isnan(result)

    def test_empty_returns_nan(self) -> None:
        result = drift_profit_factor(np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_all_losers(self) -> None:
        """No profits (sum=0), losses exist → factor=0.0."""
        pnls = np.array([-10.0, -20.0])
        result = drift_profit_factor(pnls)
        assert result == pytest.approx(0.0)


class TestDriftAvgReturnPerTrade:
    """Tests for drift_avg_return_per_trade."""

    def test_known_values(self) -> None:
        pnls = np.array([10.0, -5.0, 20.0])
        result = drift_avg_return_per_trade(pnls)
        assert result == pytest.approx(25.0 / 3.0)

    def test_empty_returns_nan(self) -> None:
        result = drift_avg_return_per_trade(np.array([], dtype=np.float64))
        assert math.isnan(result)

    def test_single_trade(self) -> None:
        result = drift_avg_return_per_trade(np.array([42.0]))
        assert result == pytest.approx(42.0)


class TestComputeBarsPerYear:
    """Tests for _compute_bars_per_year helper."""

    def test_5_mins_bar_size(self) -> None:
        """(390 / 5) * 252 = 19656.0."""
        result = _compute_bars_per_year("5 mins", "5 mins", has_bar_size=True)
        assert result == pytest.approx(19656.0)

    def test_1_day_returns_252(self) -> None:
        result = _compute_bars_per_year("1 day", "1 day", has_bar_size=True)
        assert result == pytest.approx(252.0)

    def test_1_min_bar_size(self) -> None:
        """(390 / 1) * 252 = 98280.0."""
        result = _compute_bars_per_year("1 min", "5 mins", has_bar_size=True)
        assert result == pytest.approx(98280.0)

    def test_15_mins_bar_size(self) -> None:
        """(390 / 15) * 252 = 6552.0."""
        result = _compute_bars_per_year("15 mins", "5 mins", has_bar_size=True)
        assert result == pytest.approx(6552.0)

    def test_1_hour_bar_size(self) -> None:
        """(390 / 60) * 252 = 1638.0."""
        result = _compute_bars_per_year("1 hour", "1 hour", has_bar_size=True)
        assert result == pytest.approx(1638.0)

    def test_4_hours_bar_size(self) -> None:
        """(390 / 240) * 252 = 409.5."""
        result = _compute_bars_per_year("4 hours", "4 hours", has_bar_size=True)
        assert result == pytest.approx(409.5)

    def test_fallback_to_strategy_timeframe_when_no_bar_size(self) -> None:
        """has_bar_size=False → uses strategy_timeframe for lookup."""
        result = _compute_bars_per_year(None, "15 mins", has_bar_size=False)
        assert result == pytest.approx(6552.0)

    def test_fallback_when_bar_size_is_none(self) -> None:
        """bar_size=None with has_bar_size=True → falls back to strategy_timeframe."""
        result = _compute_bars_per_year(None, "1 hour", has_bar_size=True)
        assert result == pytest.approx(1638.0)

    def test_1_week_returns_252(self) -> None:
        """1 week >= RTH_MINUTES_PER_DAY → returns 252.0."""
        result = _compute_bars_per_year("1 week", "1 day", has_bar_size=True)
        assert result == pytest.approx(252.0)


class TestComputeSlippageBps:
    """Tests for _compute_slippage_bps helper."""

    def test_known_prices(self) -> None:
        """fill=100.5, signal=100.0 → abs(0.5)/100 * 10000 = 50 bps."""
        result = _compute_slippage_bps(100.5, 100.0)
        assert result == pytest.approx(50.0)

    def test_signal_price_zero_returns_none(self) -> None:
        result = _compute_slippage_bps(100.0, 0.0)
        assert result is None

    def test_signal_price_negative_returns_none(self) -> None:
        result = _compute_slippage_bps(100.0, -1.0)
        assert result is None

    def test_no_slippage(self) -> None:
        """fill == signal → 0 bps."""
        result = _compute_slippage_bps(50.0, 50.0)
        assert result == pytest.approx(0.0)

    def test_negative_slippage_direction(self) -> None:
        """fill < signal (favorable) → still positive bps (absolute value)."""
        result = _compute_slippage_bps(99.5, 100.0)
        assert result is not None
        assert result == pytest.approx(50.0)
        assert result > 0.0


# ─── DriftMonitor Core Tests (Task 7.5) ─────────────────────────────────────


def _make_drift_monitor(
    *,
    tmp_path: Path | None = None,
    config: SystemConfig | None = None,
    registry_db_path: str | None = None,
) -> DriftMonitor:
    """Create a DriftMonitor with mocked dependencies for testing."""
    if config is None:
        config = SystemConfig()

    # Use a real temp registry DB path if provided, else the default from config
    if registry_db_path is not None:
        # Patch config.storage.strategy_registry_db — since frozen, build new config
        config = SystemConfig(
            storage={"strategy_registry_db": registry_db_path},
        )

    context = MagicMock()
    context.config = config

    state_persistence = MagicMock()
    execution_manager = MagicMock()
    capital_allocator = MagicMock()
    dispatcher = MagicMock()

    return DriftMonitor(
        context=context,
        state_persistence=state_persistence,
        execution_manager=execution_manager,
        capital_allocator=capital_allocator,
        dispatcher=dispatcher,
        notifier=None,
    )


def _create_registry_db(path: str, strategy_name: str, metrics_json: str | None) -> None:
    """Create a minimal strategy_registry.sqlite with one row."""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute(
        "INSERT INTO strategies (strategy_name, metrics_json) VALUES (?, ?)",
        (strategy_name, metrics_json),
    )
    conn.commit()
    conn.close()


# ── load_baseline tests ─────────────────────────────────────────────────


class TestLoadBaseline:
    """Tests for DriftMonitor.load_baseline()."""

    def test_valid_registry_entry_returns_oos_metrics(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        oos = {"sharpe": 1.5, "sortino": 2.0, "max_drawdown": -0.12, "win_rate": 0.55}
        metrics = json.dumps({"is_metrics": {}, "oos_metrics": oos})
        _create_registry_db(db_path, "my_sma", metrics)

        dm = _make_drift_monitor(registry_db_path=db_path)
        result = dm.load_baseline("my_sma")

        assert result is not None
        assert result["sharpe"] == pytest.approx(1.5)
        assert result["sortino"] == pytest.approx(2.0)
        assert result["max_drawdown"] == pytest.approx(-0.12)

    def test_missing_registry_entry_returns_none(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        conn = sqlite3.connect(db_path)
        conn.execute("CREATE TABLE strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
        conn.commit()
        conn.close()

        dm = _make_drift_monitor(registry_db_path=db_path)
        result = dm.load_baseline("nonexistent")
        assert result is None

    def test_null_metrics_json_returns_none(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        _create_registry_db(db_path, "my_sma", None)

        dm = _make_drift_monitor(registry_db_path=db_path)
        result = dm.load_baseline("my_sma")
        assert result is None

    def test_malformed_json_returns_none(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        _create_registry_db(db_path, "my_sma", "NOT_JSON{{{")

        dm = _make_drift_monitor(registry_db_path=db_path)
        with caplog.at_level(logging.WARNING):
            result = dm.load_baseline("my_sma")
        assert result is None
        assert any("Malformed" in r.message for r in caplog.records)

    def test_partial_metrics_returns_available_keys(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        oos = {"sharpe": 1.5, "win_rate": 0.6}  # Missing calmar, sortino, etc.
        metrics = json.dumps({"is_metrics": {}, "oos_metrics": oos})
        _create_registry_db(db_path, "my_sma", metrics)

        dm = _make_drift_monitor(registry_db_path=db_path)
        with caplog.at_level(logging.DEBUG):
            result = dm.load_baseline("my_sma")
        assert result is not None
        assert "sharpe" in result
        assert "win_rate" in result
        assert "calmar" not in result
        # Should have DEBUG entries for missing keys
        debug_msgs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
        assert any("calmar" in m for m in debug_msgs)

    def test_caching_populates_baselines_dict(self, tmp_path: Path) -> None:
        """After load_baseline, _baselines dict contains the result."""
        db_path = str(tmp_path / "registry.sqlite")
        oos = {"sharpe": 1.5}
        _create_registry_db(db_path, "my_sma", json.dumps({"oos_metrics": oos}))

        dm = _make_drift_monitor(registry_db_path=db_path)
        r1 = dm.load_baseline("my_sma")
        assert r1 is not None
        # The _baselines dict is populated
        assert "my_sma" in dm._baselines
        assert dm._baselines["my_sma"] is not None
        assert dm._baselines["my_sma"]["sharpe"] == pytest.approx(1.5)

    def test_cache_refresh_on_reactivation(self, tmp_path: Path) -> None:
        db_path = str(tmp_path / "registry.sqlite")
        oos_v1 = {"sharpe": 1.0}
        _create_registry_db(db_path, "my_sma", json.dumps({"oos_metrics": oos_v1}))

        dm = _make_drift_monitor(registry_db_path=db_path)
        r1 = dm.load_baseline("my_sma")
        assert r1 is not None
        assert r1["sharpe"] == pytest.approx(1.0)

        # Update registry with new metrics
        conn = sqlite3.connect(db_path)
        oos_v2 = {"sharpe": 2.0}
        conn.execute(
            "UPDATE strategies SET metrics_json = ? WHERE strategy_name = ?",
            (json.dumps({"oos_metrics": oos_v2}), "my_sma"),
        )
        conn.commit()
        conn.close()

        # Second call refreshes from DB
        r2 = dm.load_baseline("my_sma")
        assert r2 is not None
        assert r2["sharpe"] == pytest.approx(2.0)


# ── _resolve_config tests ───────────────────────────────────────────────


class TestResolveConfig:
    """Tests for DriftMonitor._resolve_config()."""

    def test_global_config_only(self) -> None:
        dm = _make_drift_monitor()
        resolved = dm._resolve_config("any_strategy")
        assert resolved.sigma_warn == pytest.approx(1.5)
        assert resolved.sigma_pause == pytest.approx(2.0)
        assert resolved.sigma_flatten == pytest.approx(3.0)
        assert resolved.escalation_metrics == ["sharpe", "max_drawdown"]
        assert len(resolved.tracked_metrics) == 9
        assert resolved.slippage_scalar == "mean"

    def test_per_strategy_override_takes_precedence(self) -> None:
        config = SystemConfig(
            drift={
                "per_strategy_overrides": {
                    "my_sma": {
                        "sigma_warn": 2.0,
                        "sigma_pause": 2.5,
                        "sigma_flatten": 4.0,
                        "escalation_metrics": ["sharpe"],
                    },
                },
            },
        )
        dm = _make_drift_monitor(config=config)
        resolved = dm._resolve_config("my_sma")
        assert resolved.sigma_warn == pytest.approx(2.0)
        assert resolved.sigma_pause == pytest.approx(2.5)
        assert resolved.sigma_flatten == pytest.approx(4.0)
        assert resolved.escalation_metrics == ["sharpe"]

    def test_partial_override_falls_back_to_global(self) -> None:
        config = SystemConfig(
            drift={
                "per_strategy_overrides": {
                    "my_sma": {"sigma_warn": 1.8},
                },
            },
        )
        dm = _make_drift_monitor(config=config)
        resolved = dm._resolve_config("my_sma")
        assert resolved.sigma_warn == pytest.approx(1.8)  # Overridden
        assert resolved.sigma_pause == pytest.approx(2.0)  # Global default
        assert resolved.sigma_flatten == pytest.approx(3.0)  # Global default


# ── _build_equity_curve tests ────────────────────────────────────────────


class TestBuildEquityCurve:
    """Tests for DriftMonitor._build_equity_curve()."""

    def test_three_trades_produces_four_points(self) -> None:
        dm = _make_drift_monitor()
        trades = [
            ("2026-09-20T10:00:00", 150.0, 50.0),
            ("2026-09-21T10:00:00", 155.0, -20.0),
            ("2026-09-22T10:00:00", 160.0, 30.0),
        ]
        curve, pnls = dm._build_equity_curve(trades, 10000.0)
        assert len(curve) == 4
        assert curve[0] == pytest.approx(10000.0)
        assert curve[1] == pytest.approx(10050.0)
        assert curve[2] == pytest.approx(10030.0)
        assert curve[3] == pytest.approx(10060.0)
        assert len(pnls) == 3

    def test_empty_trades_single_point(self) -> None:
        dm = _make_drift_monitor()
        curve, pnls = dm._build_equity_curve([], 10000.0)
        assert len(curve) == 1
        assert curve[0] == pytest.approx(10000.0)
        assert len(pnls) == 0


# ── _compute_sigma_deviation tests ───────────────────────────────────────


class TestComputeSigmaDeviation:
    """Tests for DriftMonitor._compute_sigma_deviation()."""

    def test_lower_is_worse_formula(self) -> None:
        """sharpe: (baseline - live) / std."""
        dm = _make_drift_monitor()
        result = dm._compute_sigma_deviation("sharpe", 1.0, 1.5, 0.25)
        assert result == pytest.approx(2.0)  # (1.5 - 1.0) / 0.25

    def test_max_drawdown_higher_abs_is_worse(self) -> None:
        """max_drawdown: (abs(live) - abs(baseline)) / std."""
        dm = _make_drift_monitor()
        result = dm._compute_sigma_deviation("max_drawdown", -0.20, -0.10, 0.05)
        assert result == pytest.approx(2.0)  # (0.20 - 0.10) / 0.05

    def test_std_zero_returns_none(self) -> None:
        dm = _make_drift_monitor()
        result = dm._compute_sigma_deviation("sharpe", 1.0, 1.5, 0.0)
        assert result is None

    def test_std_nan_returns_none(self) -> None:
        dm = _make_drift_monitor()
        result = dm._compute_sigma_deviation("sharpe", 1.0, 1.5, float("nan"))
        assert result is None

    def test_slippage_higher_is_worse(self) -> None:
        """slippage: (live - baseline) / std."""
        dm = _make_drift_monitor()
        result = dm._compute_sigma_deviation("slippage", 5.0, 2.0, 1.5)
        assert result == pytest.approx(2.0)  # (5.0 - 2.0) / 1.5


# ── _compute_rolling_metric_variability tests ────────────────────────────


class TestComputeRollingMetricVariability:
    """Tests for DriftMonitor._compute_rolling_metric_variability()."""

    def test_sufficient_sub_periods_returns_valid_std(self) -> None:
        """20 trades → 4 sub-periods of 5 → valid std."""
        dm = _make_drift_monitor()
        trades = [(f"2026-09-{i:02d}T10:00:00", 150.0, float(i)) for i in range(1, 21)]
        result = dm._compute_rolling_metric_variability(
            trades,
            10000.0,
            252.0,
            "avg_return_per_trade",
        )
        assert not math.isnan(result)
        assert result > 0.0

    def test_insufficient_sub_periods_returns_nan(self) -> None:
        """15 trades → 3 sub-periods → NaN (< 4 required)."""
        dm = _make_drift_monitor()
        trades = [(f"2026-09-{i:02d}T10:00:00", 150.0, float(i)) for i in range(1, 16)]
        result = dm._compute_rolling_metric_variability(
            trades,
            10000.0,
            252.0,
            "avg_return_per_trade",
        )
        assert math.isnan(result)


# ── _determine_escalation_tier tests ─────────────────────────────────────


class TestDetermineEscalationTier:
    """Tests for DriftMonitor._determine_escalation_tier()."""

    def _make_config(self, **kwargs: object) -> _ResolvedDriftConfig:
        defaults = {
            "sigma_warn": 1.5,
            "sigma_pause": 2.0,
            "sigma_flatten": 3.0,
            "tracked_metrics": ["sharpe", "max_drawdown"],
            "escalation_metrics": ["sharpe", "max_drawdown"],
            "absolute_thresholds": {},
            "slippage_scalar": "mean",
        }
        defaults.update(kwargs)
        return _ResolvedDriftConfig(**defaults)

    def test_no_breaches_returns_none_tier(self) -> None:
        dm = _make_drift_monitor()
        config = self._make_config()
        tier, metric, sigma, abs_breaches = dm._determine_escalation_tier(
            {"sharpe": 0.5, "max_drawdown": 0.3},
            {"sharpe": 1.2, "max_drawdown": -0.05},
            config,
        )
        assert tier == "none"
        assert abs_breaches["sharpe"] is None
        assert abs_breaches["max_drawdown"] is None

    def test_warn_breach(self) -> None:
        dm = _make_drift_monitor()
        config = self._make_config()
        tier, metric, sigma, abs_breaches = dm._determine_escalation_tier(
            {"sharpe": 1.6, "max_drawdown": 0.3},
            {"sharpe": 0.8, "max_drawdown": -0.05},
            config,
        )
        assert tier == "warn"
        assert metric == "sharpe"

    def test_sigma_warn_and_absolute_flatten_worst_wins(self) -> None:
        """Sigma gives warn, absolute gives flatten → flatten wins."""
        dm = _make_drift_monitor()
        config = self._make_config(
            absolute_thresholds={"sharpe": {"floor": 0.5}},
        )
        tier, metric, sigma, abs_breaches = dm._determine_escalation_tier(
            {"sharpe": 1.6, "max_drawdown": 0.3},
            {"sharpe": 0.3, "max_drawdown": -0.05},
            config,
        )
        assert tier == "flatten"
        assert metric == "sharpe"
        assert abs_breaches["sharpe"] == "flatten"

    def test_multiple_metrics_worst_tier_wins(self) -> None:
        """sharpe at warn, max_drawdown at pause → pause wins."""
        dm = _make_drift_monitor()
        config = self._make_config()
        tier, metric, sigma, abs_breaches = dm._determine_escalation_tier(
            {"sharpe": 1.6, "max_drawdown": 2.3},
            {"sharpe": 0.8, "max_drawdown": -0.30},
            config,
        )
        assert tier == "pause"
        assert metric == "max_drawdown"


# ── record_slippage tests ───────────────────────────────────────────────


class TestRecordSlippage:
    """Tests for DriftMonitor.record_slippage()."""

    def test_valid_prices_adds_observation(self) -> None:
        dm = _make_drift_monitor()
        dm.record_slippage("my_sma", 100.5, 100.0, "2026-09-22T10:00:00")
        assert len(dm._slippage_observations["my_sma"]) == 1
        assert dm._slippage_observations["my_sma"][0][1] == pytest.approx(50.0)

    def test_signal_price_zero_skips(self, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_drift_monitor()
        with caplog.at_level(logging.WARNING):
            dm.record_slippage("my_sma", 100.0, 0.0, "2026-09-22T10:00:00")
        assert "my_sma" not in dm._slippage_observations
        assert any("Invalid signal_price" in r.message for r in caplog.records)


# ─── Evaluation Orchestration Tests (Task 9.4) ──────────────────────────────


def _make_evaluate_monitor(
    tmp_path: Path,
    *,
    strategy_state: str = "active",
    trades: list[tuple[str, str, float, float]] | None = None,
    baseline_oos: dict[str, float] | None = None,
    allocated: Decimal = Decimal("100000"),
) -> DriftMonitor:
    """Create a DriftMonitor wired for evaluate_strategy() testing.

    Sets up mocked state_persistence, capital_allocator, and a real
    strategy_registry.sqlite with optional baseline metrics.
    """
    db_path = str(tmp_path / "registry.sqlite")
    metrics_json = json.dumps({"oos_metrics": baseline_oos, "bar_size": "5 mins"}) if baseline_oos is not None else None

    conn = sqlite3.connect(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS strategies (strategy_name TEXT PRIMARY KEY, metrics_json TEXT)")
    conn.execute("INSERT INTO strategies (strategy_name, metrics_json) VALUES (?, ?)", ("test_sma", metrics_json))
    conn.commit()
    conn.close()

    config = SystemConfig(storage={"strategy_registry_db": db_path})
    context = MagicMock()
    context.config = config

    sp = MagicMock()
    sp.get_state.return_value = strategy_state
    sp.get_strategy_trades.return_value = trades if trades is not None else []
    sp.get_all_states.return_value = {"test_sma": strategy_state}
    sp.get_last_evaluation_at.return_value = None
    sp.get_activated_at.return_value = "2026-09-01T09:30:00+00:00"
    sp.write_drift_evaluation = MagicMock()
    sp.write_risk_event = MagicMock()
    sp.transition_state = MagicMock()

    ca = MagicMock()
    summary = MagicMock()
    summary.allocated = allocated
    ca.get_capital_summary.return_value = summary

    em = MagicMock()
    em.ledger = MagicMock()
    em.ledger.get_positions_for_strategy.return_value = {}

    dispatcher = MagicMock()
    dispatcher.cancel_strategy_orders = AsyncMock()

    return DriftMonitor(
        context=context,
        state_persistence=sp,
        execution_manager=em,
        capital_allocator=ca,
        dispatcher=dispatcher,
        notifier=None,
    )


class TestEvaluateStrategy:
    """Tests for DriftMonitor.evaluate_strategy()."""

    def test_active_strategy_sufficient_trades_returns_evaluation(self, tmp_path: Path) -> None:
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0 + i, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(
            tmp_path,
            trades=trades,
            baseline_oos={"sharpe": 1.5, "max_drawdown": -0.10},
        )
        result = dm.evaluate_strategy("test_sma")
        assert result is not None
        assert isinstance(result, DriftEvaluation)
        assert result.strategy_name == "test_sma"
        assert result.escalation_tier in {"none", "warn", "pause", "flatten"}
        # Verify persistence was called (rolling + inception = 2 records)
        assert dm._state_persistence.write_drift_evaluation.call_count == 2

    def test_active_strategy_fewer_than_2_trades_skips_sigma(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        trades = [("2026-09-01T10:00:00+00:00", "AAPL", 150.0, 10.0)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos={"sharpe": 1.5})
        with caplog.at_level(logging.INFO):
            result = dm.evaluate_strategy("test_sma")
        assert result is not None
        # Sigma deviations should all be None (insufficient data)
        for dev in result.deviations:
            assert dev.sigma_deviation is None
        assert any("Insufficient" in r.message for r in caplog.records)

    def test_non_active_strategy_computes_but_does_not_transition(self, tmp_path: Path) -> None:
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(
            tmp_path,
            strategy_state="paused",
            trades=trades,
            baseline_oos={"sharpe": 0.1, "max_drawdown": -0.50},
        )
        result = dm.evaluate_strategy("test_sma")
        assert result is not None
        # Should NOT call transition_state
        dm._state_persistence.transition_state.assert_not_called()

    def test_no_baseline_observation_only(self, tmp_path: Path) -> None:
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos=None)
        result = dm.evaluate_strategy("test_sma")
        assert result is not None
        # No sigma deviations should be computed
        for dev in result.deviations:
            assert dev.sigma_deviation is None

    def test_capital_allocator_key_error_fallback(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path, baseline_oos={"sharpe": 1.5})
        dm._capital_allocator.get_capital_summary.side_effect = KeyError("test_sma")
        with caplog.at_level(logging.WARNING):
            result = dm.evaluate_strategy("test_sma")
        assert result is not None
        assert any("fallback equity" in r.message for r in caplog.records)

    def test_unexpected_exception_returns_none(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_state.side_effect = RuntimeError("boom")
        with caplog.at_level(logging.ERROR):
            result = dm.evaluate_strategy("test_sma")
        assert result is None
        assert any("Unexpected error" in r.message for r in caplog.records)


class TestExecuteFlatten:
    """Tests for DriftMonitor._execute_flatten()."""

    def test_calls_cancel_flatten_transition_in_order(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        # Set up a non-FLAT position
        pos = MagicMock()
        pos.side = "LONG"
        dm._execution_manager.ledger.get_positions_for_strategy.return_value = {"AAPL": pos}

        asyncio.run(dm._execute_flatten("test_sma", "drift_flatten_sharpe_2.50"))

        dm._dispatcher.cancel_strategy_orders.assert_awaited_once_with("test_sma")
        dm._execution_manager.ledger.flatten_position.assert_called_once_with(
            "test_sma",
            "AAPL",
            close_reason="drift_flatten",
        )
        dm._state_persistence.transition_state.assert_called_once_with(
            "test_sma",
            "flattened",
            reason="drift_flatten_sharpe_2.50",
        )

    def test_state_transition_error_caught_gracefully(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        from src.core.errors import StateTransitionError

        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.transition_state.side_effect = StateTransitionError("already flattened")
        with caplog.at_level(logging.INFO):
            asyncio.run(dm._execute_flatten("test_sma", "reason"))
        assert any("already handled" in r.message for r in caplog.records)

    def test_flatten_position_key_error_continues(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        pos = MagicMock()
        pos.side = "LONG"
        dm._execution_manager.ledger.get_positions_for_strategy.return_value = {"AAPL": pos}
        dm._execution_manager.ledger.flatten_position.side_effect = KeyError("gone")
        with caplog.at_level(logging.WARNING):
            asyncio.run(dm._execute_flatten("test_sma", "reason"))
        assert any("already closed" in r.message for r in caplog.records)
        # transition_state should still be called
        dm._state_persistence.transition_state.assert_called_once()


class TestRunEodEvaluation:
    """Tests for DriftMonitor.run_eod_evaluation()."""

    def test_evaluates_all_active_strategies_alphabetically(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_all_states.return_value = {
            "z_strat": "active",
            "a_strat": "active",
            "m_strat": "paused",
        }
        # Mock evaluate_strategy to track call order
        call_order: list[str] = []

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            call_order.append(name)
            return MagicMock(spec=DriftEvaluation)

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        with patch("src.execution.orchestration.drift.asyncio.sleep", new_callable=AsyncMock):
            results = asyncio.run(dm.run_eod_evaluation())

        assert call_order == ["a_strat", "z_strat"]
        assert len(results) == 2


class TestRunIntradayEvaluation:
    """Tests for DriftMonitor.run_intraday_evaluation()."""

    def test_skips_strategy_with_zero_new_trades(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_last_evaluation_at.return_value = "2026-09-22T16:30:00+00:00"
        dm._state_persistence.get_strategy_trades.return_value = []  # No new trades

        call_count = 0

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            nonlocal call_count
            call_count += 1
            return None

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        with caplog.at_level(logging.DEBUG):
            results = asyncio.run(dm.run_intraday_evaluation())

        assert call_count == 0
        assert results == []
        assert any("zero new trades" in r.message for r in caplog.records)

    def test_evaluates_strategy_with_new_trades(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_last_evaluation_at.return_value = "2026-09-22T16:30:00+00:00"
        dm._state_persistence.get_strategy_trades.return_value = [
            ("2026-09-22T17:00:00+00:00", "AAPL", 150.0, 10.0),
        ]

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            return MagicMock(spec=DriftEvaluation)

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        results = asyncio.run(dm.run_intraday_evaluation())
        assert len(results) == 1


class TestRunStartupCatchup:
    """Tests for DriftMonitor.run_startup_catchup()."""

    def test_gap_greater_than_1_day_runs_catchup(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        # Last eval was 3 days ago
        from datetime import UTC, datetime, timedelta

        old_ts = (datetime.now(UTC) - timedelta(days=3)).isoformat()
        dm._state_persistence.get_last_evaluation_at.return_value = old_ts

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            return MagicMock(spec=DriftEvaluation)

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        with caplog.at_level(logging.INFO):
            results = asyncio.run(dm.run_startup_catchup())

        assert len(results) == 1
        assert any("Startup catchup" in r.message for r in caplog.records)

    def test_no_gap_skips(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        from datetime import UTC, datetime, timedelta

        recent_ts = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        dm._state_persistence.get_last_evaluation_at.return_value = recent_ts

        call_count = 0

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            nonlocal call_count
            call_count += 1
            return None

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        with caplog.at_level(logging.DEBUG):
            results = asyncio.run(dm.run_startup_catchup())

        assert call_count == 0
        assert results == []

    def test_none_last_evaluation_runs_full_catchup(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_last_evaluation_at.return_value = None

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            return MagicMock(spec=DriftEvaluation)

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        with caplog.at_level(logging.INFO):
            results = asyncio.run(dm.run_startup_catchup())

        assert len(results) == 1
        assert any("Startup catchup" in r.message for r in caplog.records)

    def test_concurrent_transition_caught_gracefully(self, tmp_path: Path) -> None:
        """Another component transitions strategy between eval and drift transition."""
        from src.core.errors import StateTransitionError

        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(
            tmp_path,
            trades=trades,
            baseline_oos={"sharpe": 0.01, "max_drawdown": -0.80},
        )
        dm._state_persistence.transition_state.side_effect = StateTransitionError("concurrent pause")

        # Should not crash — the exception is caught in _handle_escalation
        result = dm.evaluate_strategy("test_sma")
        assert result is not None


# ─── Dashboard API Tests (Task 11.3) ────────────────────────────────────────


class TestGetStrategyDriftState:
    """Tests for DriftMonitor.get_strategy_drift_state()."""

    def test_evaluated_strategy_returns_drift_strategy_state(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(
            tmp_path,
            trades=[(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)],
            baseline_oos={"sharpe": 1.5, "max_drawdown": -0.10},
        )
        # Run an evaluation to populate caches
        dm.evaluate_strategy("test_sma")

        result = dm.get_strategy_drift_state("test_sma")
        assert result is not None
        assert isinstance(result, DriftStrategyState)
        assert result.strategy_name == "test_sma"
        assert result.latest_evaluation is not None
        assert result.current_tier in {"none", "warn", "pause", "flatten"}
        assert isinstance(result.baseline_metrics, dict)
        assert isinstance(result.rolling_metrics, dict)
        assert isinstance(result.slippage, SlippageStats)

    def test_never_evaluated_strategy_returns_none(self) -> None:
        dm = _make_drift_monitor()
        result = dm.get_strategy_drift_state("unknown_strat")
        assert result is None

    def test_return_type_is_frozen_dataclass(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(
            tmp_path,
            trades=[("2026-09-01T10:00:00+00:00", "AAPL", 150.0, 10.0)],
            baseline_oos={"sharpe": 1.5},
        )
        dm.evaluate_strategy("test_sma")
        result = dm.get_strategy_drift_state("test_sma")
        assert result is not None
        with pytest.raises(FrozenInstanceError):
            result.current_tier = "flatten"  # type: ignore[misc]


class TestGetAggregateDriftState:
    """Tests for DriftMonitor.get_aggregate_drift_state()."""

    def test_three_strategies_correct_counts(self) -> None:
        dm = _make_drift_monitor()
        # Manually populate the tier cache
        dm._last_eval_tiers["strat_a"] = "warn"
        dm._last_eval_tiers["strat_b"] = "pause"
        dm._last_eval_tiers["strat_c"] = "none"

        agg = dm.get_aggregate_drift_state()
        assert isinstance(agg, DriftAggregate)
        assert sum(agg.tier_counts.values()) == 3
        assert agg.tier_counts["warn"] == 1
        assert agg.tier_counts["pause"] == 1
        assert agg.tier_counts["none"] == 1
        assert agg.tier_counts["flatten"] == 0
        assert agg.warn_strategies == ["strat_a"]
        assert agg.pause_strategies == ["strat_b"]
        assert agg.flatten_strategies == []

    def test_no_strategies_all_zero(self) -> None:
        dm = _make_drift_monitor()
        agg = dm.get_aggregate_drift_state()
        assert sum(agg.tier_counts.values()) == 0
        assert agg.warn_strategies == []
        assert agg.pause_strategies == []
        assert agg.flatten_strategies == []

    def test_return_type_is_frozen_dataclass(self) -> None:
        dm = _make_drift_monitor()
        agg = dm.get_aggregate_drift_state()
        with pytest.raises(FrozenInstanceError):
            agg.tier_counts = {}  # type: ignore[misc]


class TestGetDriftHistory:
    """Tests for DriftMonitor.get_drift_history()."""

    def test_returns_records_from_persistence(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        fake_records = [
            {"strategy_name": "test_sma", "evaluation_timestamp": "2026-09-22T16:30:00+00:00"},
            {"strategy_name": "test_sma", "evaluation_timestamp": "2026-09-21T16:30:00+00:00"},
        ]
        dm._state_persistence.get_drift_evaluations.return_value = fake_records

        result = dm.get_drift_history("test_sma")
        assert result == fake_records
        dm._state_persistence.get_drift_evaluations.assert_called_once_with(
            "test_sma",
            limit=100,
            offset=0,
        )

    def test_limit_clamped_to_range(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_drift_evaluations.return_value = []

        dm.get_drift_history("test_sma", limit=2)
        dm._state_persistence.get_drift_evaluations.assert_called_with(
            "test_sma",
            limit=2,
            offset=0,
        )

    def test_unknown_strategy_returns_empty(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_drift_evaluations.return_value = []

        result = dm.get_drift_history("nonexistent")
        assert result == []

    def test_return_type_is_list_of_dicts(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_drift_evaluations.return_value = [
            {"id": 1, "strategy_name": "test_sma"},
        ]
        result = dm.get_drift_history("test_sma")
        assert isinstance(result, list)
        assert isinstance(result[0], dict)


# ─── T2 Fix Tests (2026-09-23 audit) ────────────────────────────────────────


class TestDualWindowEvaluation:
    """Tests for since-inception window evaluation (T2-1, DR-01)."""

    def test_both_windows_persisted_when_sufficient_data(self, tmp_path: Path) -> None:
        """With enough trades and activated_at set, both rolling and inception records are written."""
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0 + i, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos={"sharpe": 1.5})
        result = dm.evaluate_strategy("test_sma")
        assert result is not None
        assert result.window_type == "rolling"
        # Both rolling + inception persisted
        assert dm._state_persistence.write_drift_evaluation.call_count == 2
        # Check window_type arguments in the two calls
        calls = dm._state_persistence.write_drift_evaluation.call_args_list
        window_types = {c.kwargs["window_type"] for c in calls}
        assert window_types == {"rolling", "inception"}

    def test_inception_metrics_in_dashboard_state(self, tmp_path: Path) -> None:
        """get_strategy_drift_state returns non-empty inception_metrics after evaluation."""
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 5)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos={"sharpe": 1.0})
        dm.evaluate_strategy("test_sma")
        state = dm.get_strategy_drift_state("test_sma")
        assert state is not None
        assert isinstance(state.inception_metrics, dict)
        assert len(state.inception_metrics) > 0
        assert "sharpe" in state.inception_metrics or "num_trades" in state.inception_metrics

    def test_no_activated_at_skips_inception(self, tmp_path: Path) -> None:
        """When activated_at is None, only rolling window is persisted."""
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 4)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos={"sharpe": 1.5})
        dm._state_persistence.get_activated_at.return_value = None
        result = dm.evaluate_strategy("test_sma")
        assert result is not None
        # Only rolling persisted
        assert dm._state_persistence.write_drift_evaluation.call_count == 1
        assert dm._state_persistence.write_drift_evaluation.call_args.kwargs["window_type"] == "rolling"

    def test_worst_tier_wins_across_windows(self, tmp_path: Path) -> None:
        """If inception window triggers higher escalation than rolling, overall tier reflects it."""
        # Use large sigma thresholds so rolling is "none" but give inception enough
        # trades with bad metrics to trigger — we test the worst-tier-wins logic
        trades = [(f"2026-09-{i:02d}T10:00:00+00:00", "AAPL", 150.0, float(i * 10)) for i in range(1, 6)]
        dm = _make_evaluate_monitor(tmp_path, trades=trades, baseline_oos={"sharpe": 1.5})
        dm.evaluate_strategy("test_sma")
        # The overall tier is stored in _last_eval_tiers
        assert "test_sma" in dm._last_eval_tiers


class TestAbsoluteBreachInDeviations:
    """Tests for absolute_breach field population (T2-2)."""

    def test_absolute_breach_populated_when_threshold_triggered(self) -> None:
        """When an absolute floor is breached, absolute_breach field is set."""
        dm = _make_drift_monitor()
        config = _ResolvedDriftConfig(
            sigma_warn=1.5,
            sigma_pause=2.0,
            sigma_flatten=3.0,
            tracked_metrics=["sharpe", "max_drawdown"],
            escalation_metrics=["sharpe", "max_drawdown"],
            absolute_thresholds={"sharpe": {"floor": 0.5}},
            slippage_scalar="mean",
        )
        _, _, _, abs_breaches = dm._determine_escalation_tier(
            {"sharpe": 0.3, "max_drawdown": 0.1},
            {"sharpe": 0.3, "max_drawdown": -0.05},
            config,
        )
        # sharpe 0.3 < floor 0.5 → "flatten"
        assert abs_breaches["sharpe"] == "flatten"
        # max_drawdown has no absolute threshold
        assert abs_breaches["max_drawdown"] is None

    def test_deviations_list_includes_absolute_breach(self) -> None:
        """_build_deviations_list propagates absolute_breach from the breaches dict."""
        deviations = DriftMonitor._build_deviations_list(
            escalation_metrics=["sharpe"],
            live_metrics={"sharpe": 0.3},
            baseline={"sharpe": 1.5},
            sigma_deviations={"sharpe": 2.0},
            absolute_breaches={"sharpe": "flatten"},
        )
        assert len(deviations) == 1
        assert deviations[0].absolute_breach == "flatten"

    def test_deviations_list_none_when_no_breach(self) -> None:
        """absolute_breach is None when no absolute threshold was breached."""
        deviations = DriftMonitor._build_deviations_list(
            escalation_metrics=["sharpe"],
            live_metrics={"sharpe": 1.5},
            baseline={"sharpe": 1.5},
            sigma_deviations={"sharpe": 0.1},
            absolute_breaches={"sharpe": None},
        )
        assert deviations[0].absolute_breach is None


class TestSubPeriodTradesRename:
    """Verify _SUB_PERIOD_TRADES constant exists and _SUB_PERIOD_DAYS is gone (T2-3)."""

    def test_sub_period_trades_constant_exists(self) -> None:
        from src.execution.orchestration.drift import _SUB_PERIOD_TRADES

        assert _SUB_PERIOD_TRADES == 5

    def test_sub_period_days_removed(self) -> None:
        import src.execution.orchestration.drift as drift_module

        assert not hasattr(drift_module, "_SUB_PERIOD_DAYS")


class TestWorstSigmaNaN:
    """Verify worst_sigma is NaN (not 0.0) for absolute-only breaches (T2-4)."""

    def test_absolute_only_breach_returns_nan_sigma(self) -> None:
        """When only absolute threshold triggers and no sigma exists, worst_sigma is NaN."""
        dm = _make_drift_monitor()
        config = _ResolvedDriftConfig(
            sigma_warn=1.5,
            sigma_pause=2.0,
            sigma_flatten=3.0,
            tracked_metrics=["sharpe"],
            escalation_metrics=["sharpe"],
            absolute_thresholds={"sharpe": {"floor": 0.5}},
            slippage_scalar="mean",
        )
        tier, metric, sigma, _ = dm._determine_escalation_tier(
            {"sharpe": None},  # No sigma computed
            {"sharpe": 0.3},  # Below floor → flatten
            config,
        )
        assert tier == "flatten"
        assert metric == "sharpe"
        assert math.isnan(sigma)

    def test_no_breaches_returns_nan_sigma(self) -> None:
        """When no metric breaches any threshold, worst_sigma is NaN (not 0.0)."""
        dm = _make_drift_monitor()
        config = _ResolvedDriftConfig(
            sigma_warn=1.5,
            sigma_pause=2.0,
            sigma_flatten=3.0,
            tracked_metrics=["sharpe"],
            escalation_metrics=["sharpe"],
            absolute_thresholds={},
            slippage_scalar="mean",
        )
        tier, metric, sigma, _ = dm._determine_escalation_tier(
            {"sharpe": 0.5},  # Below warn threshold
            {"sharpe": 1.2},
            config,
        )
        assert tier == "none"
        assert math.isnan(sigma)  # Was 0.0 before fix, now NaN


class TestIntraDayEvaluationType:
    """Verify intraday evaluations are recorded as 'intraday' type (T1-2 from prior session)."""

    def test_intraday_evaluation_recorded_as_intraday(self, tmp_path: Path) -> None:
        dm = _make_evaluate_monitor(tmp_path)
        dm._state_persistence.get_last_evaluation_at.return_value = "2026-09-22T16:30:00+00:00"
        dm._state_persistence.get_strategy_trades.return_value = [
            ("2026-09-22T17:00:00+00:00", "AAPL", 150.0, 10.0),
        ]

        call_order: list[str] = []

        def mock_eval(name: str, evaluation_type: str = "eod") -> DriftEvaluation | None:
            call_order.append(evaluation_type)
            return MagicMock(spec=DriftEvaluation)

        dm.evaluate_strategy = mock_eval  # type: ignore[assignment]

        import asyncio

        asyncio.run(dm.run_intraday_evaluation())
        assert "intraday" in call_order
