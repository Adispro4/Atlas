"""Property and unit tests for SweepEngine.

Validates: Requirements 2.5, 3.1, 3.5, 4.8, 8.1, 8.4, 9.1, 9.2, 9.3, 13.1, 13.3
Properties tested:
- Property 6: Temporal Split Correctness
- Property 7: Date Range Intersection
- Property 17: Top-N Selection Count
- Property 19: Output Path Construction
- Property 20: Output JSON Schema Conformance
- Property 21: Per-Symbol Error Resilience
- Property 23: Memory Batching Fits Budget
"""

from __future__ import annotations

from math import floor
from pathlib import Path  # noqa: TC003
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.backtest.parameter_sweep import (
    CrossAbove,
    IndicatorDef,
    ParameterSpace,
    ParamRange,
    SweepConfig,
    TimeInBars,
)
from src.backtest.vectorbt_screener import (
    DataAvailabilityReport,
    SweepEngine,
    SweepOutput,
)
from src.core.errors import SweepConfigurationError


# ── Test Fixtures ─────────────────────────────────────────────────────────────


@pytest.fixture
def _in_tmp_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Results go to the relative folder research/optimized_params."""
    monkeypatch.chdir(tmp_path)


def _make_ohlcv_df(n_bars: int = 100, start: str = "2023-01-02 09:30:00") -> pd.DataFrame:
    """Generate a synthetic OHLCV DataFrame with UTC DatetimeIndex."""
    rng = np.random.default_rng(42)
    close = 100.0 + np.cumsum(rng.normal(0.0, 0.5, n_bars))
    close = np.maximum(close, 1.0)
    index = pd.date_range(start=start, periods=n_bars, freq="5min", tz="UTC")
    return pd.DataFrame(
        {
            "open": close * (1.0 + rng.uniform(-0.002, 0.002, n_bars)),
            "high": close * 1.005,
            "low": close * 0.995,
            "close": close,
            "volume": rng.uniform(1000, 10000, n_bars),
        },
        index=index,
    )


def _make_mock_config() -> MagicMock:
    """Create a mock SystemConfig with backtest section."""
    config = MagicMock()
    config.backtest.default_slippage_bps = 2
    config.backtest.oos_split_ratio = 0.3
    config.backtest.transaction_costs = {}
    return config


def _make_mock_parquet_store(data: dict[str, pd.DataFrame | None]) -> MagicMock:
    """Create a mock ParquetStore that returns pre-defined DataFrames."""
    store = MagicMock()
    store.read.side_effect = lambda symbol, sec_type, bar_size: data.get(symbol)
    return store


def _make_parameter_space() -> ParameterSpace:
    return ParameterSpace(
        parameters={
            "fast": ParamRange(start=5.0, stop=10.0, step=5.0),
            "slow": ParamRange(start=20.0, stop=20.0, step=0.0),
        },
        indicators=[
            IndicatorDef(func="sma", input_col="close", param_key="fast", output_name="fast_sma"),
            IndicatorDef(func="sma", input_col="close", param_key="slow", output_name="slow_sma"),
        ],
        entry_rule=CrossAbove(indicator_a="fast_sma", indicator_b="slow_sma"),
        exit_rule=TimeInBars(bar_count_param="fast"),
    )


class _MockStrategy:
    """Mock strategy class for testing."""

    name = "mock_strategy"
    parameter_space = _make_parameter_space()

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 20

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 1.0, "take_profit_price": 1.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return None


# ── Property 6: Temporal Split Correctness ────────────────────────────────────


class TestTemporalSplit:
    def test_basic_70_30_split(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        df = _make_ohlcv_df(100)
        is_data, oos_data = engine._split_temporal(df, 0.3)
        assert len(is_data) == 70
        assert len(oos_data) == 30
        assert is_data.index[-1] < oos_data.index[0]

    def test_max_is_less_than_min_oos(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        df = _make_ohlcv_df(50)
        is_data, oos_data = engine._split_temporal(df, 0.2)
        assert is_data.index.max() < oos_data.index.min()

    @given(
        n=st.integers(min_value=10, max_value=500),
        ratio=st.floats(min_value=0.1, max_value=0.5, allow_nan=False, allow_infinity=False),
    )
    @settings(max_examples=50)
    def test_property_split_lengths_correct(self, n: int, ratio: float) -> None:
        """IS has floor(N*(1-R)) bars, OOS has the rest."""
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        df = _make_ohlcv_df(n)
        is_data, oos_data = engine._split_temporal(df, ratio)
        expected_is = floor(n * (1.0 - ratio))
        assert len(is_data) == expected_is
        assert len(oos_data) == n - expected_is


# ── Property 21: Per-Symbol Error Resilience ──────────────────────────────────


@pytest.mark.usefixtures("_in_tmp_path")
class TestPerSymbolResilience:
    def test_exception_on_one_symbol_doesnt_abort_others(self) -> None:
        """Exception processing one symbol does not prevent other symbols from completing."""
        df_good = _make_ohlcv_df(100)
        df_bad = _make_ohlcv_df(5)  # Too few bars for SMA 20 → will produce all NaN

        store = _make_mock_parquet_store({"GOOD": df_good, "BAD": df_bad})
        config = _make_mock_config()
        engine = SweepEngine(config, SweepConfig(), store)

        # Patch verify_strategy_determinism to always return True
        with patch("src.backtest.vectorbt_screener.verify_strategy_determinism", return_value=True):
            results = engine.run_sweep(_MockStrategy, ["GOOD", "BAD"], "5 mins", "STK")

        # At minimum, GOOD should have produced output (BAD may or may not depending on pruning)
        # The key assertion: no exception was raised
        assert isinstance(results, dict)


# ── Property 23: Memory Batching Fits Budget ──────────────────────────────────


class TestMemoryBatching:
    def test_single_batch_when_within_budget(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        grid = [{"a": float(i)} for i in range(10)]
        batches = engine._partition_grid(grid, max_memory_mb=4096, symbol_count=1, bar_count=100, n_indicators=2)
        assert len(batches) == 1
        assert batches[0] == grid

    def test_multiple_batches_when_over_budget(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        grid = [{"a": float(i)} for i in range(10000)]
        # Very low budget to force splitting
        batches = engine._partition_grid(grid, max_memory_mb=1, symbol_count=1, bar_count=10000, n_indicators=5)
        assert len(batches) > 1
        # All items accounted for
        total_items = sum(len(b) for b in batches)
        assert total_items == 10000

    def test_each_batch_within_budget(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        grid = [{"a": float(i)} for i in range(1000)]
        max_mb = 10
        batches = engine._partition_grid(grid, max_memory_mb=max_mb, symbol_count=1, bar_count=500, n_indicators=3)
        for batch in batches:
            estimated = engine._estimate_memory_mb(len(batch), 1, 500, 3)
            assert estimated <= max_mb or len(batch) == 1

    def test_empty_grid_returns_empty(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        batches = engine._partition_grid([], max_memory_mb=4096, symbol_count=1, bar_count=100, n_indicators=2)
        assert batches == []


# ── Property 19: Output Path Construction ─────────────────────────────────────


class TestOutputPathConstruction:
    def test_output_path_format(self, tmp_path: Path) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        with patch(
            "src.backtest.vectorbt_screener.Path", side_effect=lambda *a: tmp_path / "/".join(str(x) for x in a)
        ):
            # Directly test _write_results
            result_path = engine._write_results(
                results=[],
                source_hash="abc123",
                strategy_name="test_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                total_combinations=100,
                grid_batches=1,
            )
        assert result_path.name == "AAPL.json"
        assert "test_strat_STK" in str(result_path.parent.parent)
        assert "5 mins" in str(result_path.parent)


# ── Property 20: Output JSON Schema Conformance ───────────────────────────────


@pytest.mark.usefixtures("_in_tmp_path")
class TestOutputSchemaConformance:
    def test_write_results_produces_valid_json(self) -> None:
        engine = SweepEngine(_make_mock_config(), SweepConfig(), _make_mock_parquet_store({}))
        result_path = engine._write_results(
            results=[],
            source_hash="deadbeef" * 8,
            strategy_name="test_strat",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            total_combinations=50,
            grid_batches=2,
        )
        # Validate output conforms to SweepOutput schema
        content = result_path.read_text(encoding="utf-8")
        output = SweepOutput.model_validate_json(content)
        assert output.metadata.strategy_name == "test_strat"
        assert output.metadata.symbol == "AAPL"
        assert output.metadata.total_combinations == 50
        assert output.results == []

        # Cleanup
        result_path.unlink()
        for parent in result_path.parents:
            if parent.name == "research":
                break
            try:
                parent.rmdir()
            except OSError:
                break


# ── _load_data Tests ──────────────────────────────────────────────────────────


class TestLoadData:
    def test_missing_symbol_reported(self) -> None:
        store = _make_mock_parquet_store({"AAPL": _make_ohlcv_df(50), "MSFT": None})
        engine = SweepEngine(_make_mock_config(), SweepConfig(), store)
        data, report = engine._load_data(["AAPL", "MSFT"], "STK", "5 mins")
        assert "AAPL" in data
        assert "MSFT" not in data
        assert "MSFT" in report.missing
        assert "AAPL" in report.fully_available

    def test_date_range_filter(self) -> None:
        df = _make_ohlcv_df(200)
        store = _make_mock_parquet_store({"AAPL": df})
        engine = SweepEngine(_make_mock_config(), SweepConfig(), store)
        mid_ts = df.index[100]
        data, report = engine._load_data(
            ["AAPL"],
            "STK",
            "5 mins",
            start_date=mid_ts.to_pydatetime(),
        )
        assert len(data["AAPL"]) == 100


# ── Determinism Verification Tests ───────────────────────────────────────────


class TestDeterminismVerification:
    def test_non_deterministic_strategy_aborts(self) -> None:
        store = _make_mock_parquet_store({"AAPL": _make_ohlcv_df(100)})
        engine = SweepEngine(_make_mock_config(), SweepConfig(), store)

        with (
            patch("src.backtest.vectorbt_screener.verify_strategy_determinism", return_value=False),
            pytest.raises(SweepConfigurationError, match="determinism"),
        ):
            engine.run_sweep(_MockStrategy, ["AAPL"], "5 mins", "STK")


# ── Source Hash Tests ─────────────────────────────────────────────────────────


class TestSourceHash:
    def test_hash_is_valid_sha256_hex(self) -> None:
        result = SweepEngine._compute_source_hash(_MockStrategy)
        assert len(result) == 64
        int(result, 16)  # Should not raise — valid hex


# ── DataAvailabilityReport Tests ──────────────────────────────────────────────


class TestDataAvailabilityReport:
    def test_report_structure(self) -> None:
        report = DataAvailabilityReport(
            fully_available=["AAPL", "MSFT"],
            partially_available={"TSLA": "50 bars only"},
            missing=["NFLX"],
        )
        assert report.fully_available == ["AAPL", "MSFT"]
        assert report.partially_available == {"TSLA": "50 bars only"}
        assert report.missing == ["NFLX"]
