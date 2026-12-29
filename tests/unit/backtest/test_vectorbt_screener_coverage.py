"""Additional unit tests for vectorbt_screener.py — coverage improvement.

Targets signal rule evaluation paths (AllOf, AnyOf, TimeInBars), IS/OOS split,
pruning logic, memory estimation, data loading edge cases, and helper functions
to raise coverage from 71% toward 80%.

B-024: vectorbt_screener.py coverage gap.
"""

from __future__ import annotations

from datetime import UTC
from unittest.mock import MagicMock

import numpy as np
import pandas as pd

from src.backtest.parameter_sweep import (
    AllOf,
    AnyOf,
    CrossAbove,
    CrossBelow,
    ThresholdAbove,
    ThresholdBelow,
    TimeInBars,
)
from src.backtest.vectorbt_screener import (
    DataAvailabilityReport,
    MetricsProfile,
    SweepEngine,
    SweepMetadata,
    VectorbtAdapter,
)


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_adapter(slippage_bps: float = 2.0) -> VectorbtAdapter:
    """Create a VectorbtAdapter with default params."""
    return VectorbtAdapter(
        slippage_bps=slippage_bps,
        commission_rate=0.005,
        commission_minimum=1.0,
        commission_maximum_pct=0.5,
    )


def _make_price_data(n_bars: int = 100) -> dict[str, np.ndarray]:
    """Create synthetic price data dict."""
    close = 100.0 + np.cumsum(np.random.default_rng(42).normal(0, 1, n_bars))
    return {
        "open": close - 0.5,
        "high": close + 1.0,
        "low": close - 1.0,
        "close": close.astype(np.float64),
        "volume": np.ones(n_bars, dtype=np.float64) * 10000,
    }


def _make_sweep_engine() -> SweepEngine:
    """Create a SweepEngine with minimal mocks."""
    config = MagicMock()
    config.backtest.default_slippage_bps = 2
    config.backtest.oos_split_ratio = 0.3
    config.backtest.transaction_costs = MagicMock()
    config.backtest.transaction_costs.__contains__ = MagicMock(return_value=False)
    config.storage.strategy_registry_db = "mock_registry.sqlite"
    config.storage.historical_data_path = "mock_data"

    sweep_config = MagicMock()
    sweep_config.pruning.min_trades = 5
    sweep_config.pruning.min_sharpe = 0.0
    sweep_config.ranking.metric = "sharpe"
    sweep_config.ranking.top_n = 5
    sweep_config.memory_budget_mb = 1024
    sweep_config.max_memory_mb = 1024

    return SweepEngine(
        system_config=config,
        sweep_config=sweep_config,
        parquet_store=MagicMock(),
    )


# ══════════════════════════════════════════════════════════════════════════════
# VectorbtAdapter — Signal Rule Evaluation
# ══════════════════════════════════════════════════════════════════════════════


class TestEvaluateRuleCrossAbove:
    """Tests for CrossAbove signal rule evaluation."""

    def test_cross_above_basic(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 5, 1
        # indicator_a crosses above indicator_b at bar 2
        outputs = {
            "fast": np.array([[0.0], [0.5], [1.5], [1.8], [1.2]], dtype=np.float64),
            "slow": np.array([[1.0], [1.0], [1.0], [1.0], [1.0]], dtype=np.float64),
        }
        rule = CrossAbove(indicator_a="fast", indicator_b="slow")
        result = adapter._evaluate_rule(rule, outputs, [{}], n_bars, n_combos)
        assert result.shape == (5, 1)
        # Bar 2: prev(0.5 <= 1.0)=True, curr(1.5 > 1.0)=True → cross
        assert result[2, 0] is np.True_


class TestEvaluateRuleCrossBelow:
    """Tests for CrossBelow signal rule evaluation."""

    def test_cross_below_basic(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 5, 1
        outputs = {
            "fast": np.array([[1.5], [1.0], [0.5], [0.3], [0.8]], dtype=np.float64),
            "slow": np.array([[1.0], [1.0], [1.0], [1.0], [1.0]], dtype=np.float64),
        }
        rule = CrossBelow(indicator_a="fast", indicator_b="slow")
        result = adapter._evaluate_rule(rule, outputs, [{}], n_bars, n_combos)
        assert result.shape == (5, 1)
        # Bar 2: prev(1.0 >= 1.0)=True, curr(0.5 < 1.0)=True → cross
        assert result[2, 0] is np.True_


class TestEvaluateRuleThresholdAbove:
    """Tests for ThresholdAbove signal rule evaluation."""

    def test_threshold_above(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 3, 2
        outputs = {
            "rsi": np.array([[30.0, 30.0], [70.0, 50.0], [80.0, 80.0]], dtype=np.float64),
        }
        grid = [{"rsi_threshold": 60.0}, {"rsi_threshold": 75.0}]
        rule = ThresholdAbove(indicator="rsi", threshold_param="rsi_threshold")
        result = adapter._evaluate_rule(rule, outputs, grid, n_bars, n_combos)
        assert result[0, 0] is np.False_  # 30 > 60 = False
        assert result[1, 0] is np.True_  # 70 > 60 = True
        assert result[2, 1] is np.True_  # 80 > 75 = True
        assert result[1, 1] is np.False_  # 50 > 75 = False


class TestEvaluateRuleThresholdBelow:
    """Tests for ThresholdBelow signal rule evaluation."""

    def test_threshold_below(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 3, 1
        outputs = {
            "rsi": np.array([[30.0], [70.0], [20.0]], dtype=np.float64),
        }
        grid = [{"rsi_threshold": 40.0}]
        rule = ThresholdBelow(indicator="rsi", threshold_param="rsi_threshold")
        result = adapter._evaluate_rule(rule, outputs, grid, n_bars, n_combos)
        assert result[0, 0] is np.True_  # 30 < 40
        assert result[1, 0] is np.False_  # 70 < 40
        assert result[2, 0] is np.True_  # 20 < 40


class TestEvaluateRuleTimeInBars:
    """Tests for TimeInBars signal rule evaluation as entry rule."""

    def test_time_in_bars_returns_all_false(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 10, 2
        rule = TimeInBars(bar_count_param="hold_bars")
        result = adapter._evaluate_rule(rule, {}, [{}] * 2, n_bars, n_combos)
        assert result.shape == (10, 2)
        assert not result.any()


class TestEvaluateRuleAnyOf:
    """Tests for AnyOf (OR combinator) signal rule evaluation."""

    def test_anyof_combines_with_or(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 3, 1
        outputs = {
            "rsi": np.array([[30.0], [70.0], [50.0]], dtype=np.float64),
        }
        grid = [{"rsi_high": 60.0, "rsi_low": 40.0}]
        rule = AnyOf(
            rules=[
                ThresholdAbove(indicator="rsi", threshold_param="rsi_high"),
                ThresholdBelow(indicator="rsi", threshold_param="rsi_low"),
            ]
        )
        result = adapter._evaluate_rule(rule, outputs, grid, n_bars, n_combos)
        assert result[0, 0] is np.True_  # 30 < 40 → True
        assert result[1, 0] is np.True_  # 70 > 60 → True
        assert result[2, 0] is np.False_  # 50 not > 60 and not < 40


class TestEvaluateRuleAllOf:
    """Tests for AllOf (AND combinator) signal rule evaluation."""

    def test_allof_combines_with_and(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 3, 1
        outputs = {
            "rsi": np.array([[30.0], [70.0], [50.0]], dtype=np.float64),
            "macd": np.array([[1.0], [2.0], [-1.0]], dtype=np.float64),
        }
        grid = [{"rsi_thresh": 40.0, "macd_thresh": 0.0}]
        rule = AllOf(
            rules=[
                ThresholdAbove(indicator="rsi", threshold_param="rsi_thresh"),
                ThresholdAbove(indicator="macd", threshold_param="macd_thresh"),
            ]
        )
        result = adapter._evaluate_rule(rule, outputs, grid, n_bars, n_combos)
        assert result[0, 0] is np.False_  # rsi(30) > 40 = False
        assert result[1, 0] is np.True_  # rsi(70) > 40 AND macd(2) > 0
        assert result[2, 0] is np.False_  # macd(-1) > 0 = False

    def test_allof_single_false_returns_false(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 2, 1
        outputs = {
            "a": np.array([[1.0], [1.0]], dtype=np.float64),
            "b": np.array([[0.0], [0.0]], dtype=np.float64),
        }
        grid = [{"thresh": 0.5}]
        rule = AllOf(
            rules=[
                ThresholdAbove(indicator="a", threshold_param="thresh"),
                ThresholdAbove(indicator="b", threshold_param="thresh"),
            ]
        )
        result = adapter._evaluate_rule(rule, outputs, grid, n_bars, n_combos)
        assert result[0, 0] is np.False_  # b(0) > 0.5 = False


class TestEvaluateRuleUnknownType:
    """Tests for unknown rule types returning zeros."""

    def test_unknown_rule_returns_zeros(self) -> None:
        adapter = _make_adapter()
        n_bars, n_combos = 5, 2
        # Create a mock rule that's not any known type
        unknown_rule = MagicMock()
        unknown_rule.__class__ = type("UnknownRule", (), {})
        result = adapter._evaluate_rule(unknown_rule, {}, [{}] * 2, n_bars, n_combos)
        assert result.shape == (5, 2)
        assert not result.any()


# ══════════════════════════════════════════════════════════════════════════════
# VectorbtAdapter — _find_time_in_bars
# ══════════════════════════════════════════════════════════════════════════════


class TestFindTimeInBars:
    """Tests for _find_time_in_bars static method."""

    def test_direct_time_in_bars(self) -> None:
        rule = TimeInBars(bar_count_param="hold")
        result = VectorbtAdapter._find_time_in_bars(rule)
        assert result is rule

    def test_anyof_wrapped(self) -> None:
        tib = TimeInBars(bar_count_param="hold")
        rule = AnyOf(rules=[CrossAbove(indicator_a="a", indicator_b="b"), tib])
        result = VectorbtAdapter._find_time_in_bars(rule)
        assert result is tib

    def test_allof_wrapped(self) -> None:
        tib = TimeInBars(bar_count_param="hold")
        rule = AllOf(rules=[CrossAbove(indicator_a="a", indicator_b="b"), tib])
        result = VectorbtAdapter._find_time_in_bars(rule)
        assert result is tib

    def test_no_time_in_bars_returns_none(self) -> None:
        rule = CrossAbove(indicator_a="a", indicator_b="b")
        result = VectorbtAdapter._find_time_in_bars(rule)
        assert result is None

    def test_anyof_without_tib_returns_none(self) -> None:
        rule = AnyOf(
            rules=[
                CrossAbove(indicator_a="a", indicator_b="b"),
                ThresholdAbove(indicator="rsi", threshold_param="t"),
            ]
        )
        result = VectorbtAdapter._find_time_in_bars(rule)
        assert result is None


# ══════════════════════════════════════════════════════════════════════════════
# SweepEngine helpers
# ══════════════════════════════════════════════════════════════════════════════


class TestSanitizeMetrics:
    """Tests for SweepEngine._sanitize_metrics."""

    def test_nan_converted_to_none(self) -> None:
        result = SweepEngine._sanitize_metrics({"sharpe": float("nan"), "calmar": 1.5})
        assert result["sharpe"] is None
        assert result["calmar"] == 1.5

    def test_all_valid_unchanged(self) -> None:
        metrics = {"sharpe": 1.2, "max_drawdown": -0.15}
        result = SweepEngine._sanitize_metrics(metrics)
        assert result == metrics

    def test_all_nan(self) -> None:
        result = SweepEngine._sanitize_metrics({"a": float("nan"), "b": float("nan")})
        assert result["a"] is None
        assert result["b"] is None

    def test_empty_dict(self) -> None:
        assert SweepEngine._sanitize_metrics({}) == {}


class TestBarSizeToMinutes:
    """Tests for SweepEngine._bar_size_to_minutes."""

    def test_5_mins(self) -> None:
        assert SweepEngine._bar_size_to_minutes("5 mins") == 5.0

    def test_1_hour(self) -> None:
        assert SweepEngine._bar_size_to_minutes("1 hour") == 60.0

    def test_1_day(self) -> None:
        assert SweepEngine._bar_size_to_minutes("1 day") == 390.0

    def test_1_min(self) -> None:
        assert SweepEngine._bar_size_to_minutes("1 min") == 1.0

    def test_unknown_defaults_to_5(self) -> None:
        assert SweepEngine._bar_size_to_minutes("unknown") == 5.0


class TestSecTypeToCostKey:
    """Tests for SweepEngine._sec_type_to_cost_key."""

    def test_stk_maps_to_equities(self) -> None:
        assert SweepEngine._sec_type_to_cost_key("STK") == "equities"

    def test_fut_maps_to_futures(self) -> None:
        assert SweepEngine._sec_type_to_cost_key("FUT") == "futures"

    def test_opt_maps_to_options(self) -> None:
        assert SweepEngine._sec_type_to_cost_key("OPT") == "options"

    def test_cash_maps_to_fx(self) -> None:
        assert SweepEngine._sec_type_to_cost_key("CASH") == "fx"

    def test_unknown_defaults_to_equities(self) -> None:
        assert SweepEngine._sec_type_to_cost_key("UNKNOWN") == "equities"


class TestComputeSourceHash:
    """Tests for SweepEngine._compute_source_hash."""

    def test_returns_hex_string(self) -> None:
        class FakeStrategy:
            pass

        result = SweepEngine._compute_source_hash(FakeStrategy)
        assert isinstance(result, str)
        assert len(result) == 64  # SHA-256 hex

    def test_builtin_type_returns_name_hash(self) -> None:
        # Built-in types can't be inspected for source file — falls back to name hash
        result = SweepEngine._compute_source_hash(int)
        assert isinstance(result, str)
        assert len(result) == 64


class TestSplitTemporal:
    """Tests for SweepEngine._split_temporal."""

    def test_70_30_split(self) -> None:
        engine = _make_sweep_engine()
        df = pd.DataFrame({"close": range(100)}, index=pd.date_range("2024-01-01", periods=100, freq="D", tz=UTC))
        is_data, oos_data = engine._split_temporal(df, 0.3)
        assert len(is_data) == 70
        assert len(oos_data) == 30

    def test_50_50_split(self) -> None:
        engine = _make_sweep_engine()
        df = pd.DataFrame({"close": range(10)}, index=pd.date_range("2024-01-01", periods=10, freq="D", tz=UTC))
        is_data, oos_data = engine._split_temporal(df, 0.5)
        assert len(is_data) == 5
        assert len(oos_data) == 5


class TestEstimateMemoryMb:
    """Tests for SweepEngine._estimate_memory_mb."""

    def test_positive_result(self) -> None:
        engine = _make_sweep_engine()
        mb = engine._estimate_memory_mb(grid_size=100, symbol_count=1, bar_count=1000, n_indicators=5)
        assert mb > 0

    def test_larger_grid_more_memory(self) -> None:
        engine = _make_sweep_engine()
        small = engine._estimate_memory_mb(grid_size=10, symbol_count=1, bar_count=100, n_indicators=3)
        large = engine._estimate_memory_mb(grid_size=100, symbol_count=1, bar_count=100, n_indicators=3)
        assert large > small


class TestPartitionGrid:
    """Tests for SweepEngine._partition_grid."""

    def test_empty_grid(self) -> None:
        engine = _make_sweep_engine()
        assert engine._partition_grid([], 1024, 1, 100, 3) == []

    def test_single_batch_fits(self) -> None:
        engine = _make_sweep_engine()
        grid = [{"a": i} for i in range(10)]
        batches = engine._partition_grid(grid, 999999, 1, 100, 3)
        assert len(batches) == 1
        assert len(batches[0]) == 10

    def test_multiple_batches_when_exceeds_budget(self) -> None:
        engine = _make_sweep_engine()
        grid = [{"a": i} for i in range(1000)]
        # Use a very small budget to force multiple batches
        batches = engine._partition_grid(grid, 1, 1, 10000, 10)
        assert len(batches) > 1
        # All items preserved
        total = sum(len(b) for b in batches)
        assert total == 1000


class TestPruneCandidates:
    """Tests for SweepEngine._prune_candidates."""

    def test_prunes_zero_trades(self) -> None:
        engine = _make_sweep_engine()
        metrics = [
            {"num_trades": 0.0, "sharpe": 1.0},
            {"num_trades": 10.0, "sharpe": 1.0},
        ]
        result = engine._prune_candidates(metrics)
        assert result == [1]

    def test_prunes_nan_trades(self) -> None:
        engine = _make_sweep_engine()
        metrics = [
            {"num_trades": float("nan"), "sharpe": 1.0},
            {"num_trades": 10.0, "sharpe": 0.5},
        ]
        result = engine._prune_candidates(metrics)
        assert result == [1]

    def test_prunes_below_min_trades(self) -> None:
        engine = _make_sweep_engine()
        # min_trades is 5 per mock config
        metrics = [
            {"num_trades": 3.0, "sharpe": 2.0},  # below min_trades
            {"num_trades": 10.0, "sharpe": 1.0},
        ]
        result = engine._prune_candidates(metrics)
        assert result == [1]

    def test_nan_sharpe_not_penalized(self) -> None:
        engine = _make_sweep_engine()
        metrics = [
            {"num_trades": 10.0, "sharpe": float("nan")},
        ]
        result = engine._prune_candidates(metrics)
        assert result == [0]

    def test_empty_metrics_returns_empty(self) -> None:
        engine = _make_sweep_engine()
        assert engine._prune_candidates([]) == []


class TestDfToPriceDict:
    """Tests for SweepEngine._df_to_price_dict."""

    def test_converts_correctly(self) -> None:
        engine = _make_sweep_engine()
        df = pd.DataFrame(
            {
                "open": [100.0],
                "high": [105.0],
                "low": [99.0],
                "close": [103.0],
                "volume": [50000.0],
            }
        )
        result = engine._df_to_price_dict(df)
        assert list(result.keys()) == ["open", "high", "low", "close", "volume"]
        assert result["close"][0] == 103.0
        assert result["close"].dtype == np.float64


# ══════════════════════════════════════════════════════════════════════════════
# Pydantic Model edge cases
# ══════════════════════════════════════════════════════════════════════════════


class TestDataAvailabilityReport:
    """Tests for DataAvailabilityReport model."""

    def test_defaults(self) -> None:
        report = DataAvailabilityReport(
            fully_available=["AAPL"],
            partially_available={"MSFT": "partial"},
            missing=["GOOG"],
        )
        assert report.fully_available == ["AAPL"]
        assert report.missing == ["GOOG"]


class TestMetricsProfile:
    """Tests for MetricsProfile model with None fields."""

    def test_all_none(self) -> None:
        m = MetricsProfile()
        assert m.sharpe is None
        assert m.sortino is None
        assert m.calmar is None
        assert m.max_drawdown is None


class TestSweepMetadataDateFields:
    """Tests for SweepMetadata date fields."""

    def test_date_fields_optional(self) -> None:
        m = SweepMetadata(
            strategy_name="test",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            source_hash="abc",
            timestamp="2024-01-01T00:00:00",
            oos_split_ratio=0.3,
            total_combinations=10,
            grid_batches=1,
        )
        assert m.data_start_date is None
        assert m.data_end_date is None

    def test_date_fields_populated(self) -> None:
        m = SweepMetadata(
            strategy_name="test",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            source_hash="abc",
            timestamp="2024-01-01T00:00:00",
            oos_split_ratio=0.3,
            total_combinations=10,
            grid_batches=1,
            data_start_date="2020-01-01",
            data_end_date="2024-01-01",
        )
        assert m.data_start_date == "2020-01-01"
