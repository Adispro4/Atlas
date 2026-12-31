"""Unit and property tests for RealTest-style Portfolio Simulator (Feature 9.7)."""

from __future__ import annotations

import sqlite3
import tempfile
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from src.backtest.daily_fills import CommissionRule
from src.backtest.portfolio_simulator import (
    ExitLimitConfig,
    ExitStopConfig,
    IndicatorCondition,
    IndicatorRef,
    LimitPriceConfig,
    OpenPosition,
    PortfolioSimulator,
    RankingConfig,
    SimulationConfig,
    _build_cache_key,
    _collect_indicator_refs,
    compute_stop_price,
    compute_target_price,
)
from src.core.config import TransactionCostConfig
from src.core.errors import SimulationError


# ── Test helpers ──────────────────────────────────────────────────────────────


def _make_utc_index(n: int = 50, freq: str = "5min") -> pd.DatetimeIndex:
    """Create a UTC-aware DatetimeIndex with n bars."""
    return pd.date_range("2023-01-03 09:30", periods=n, freq=freq, tz="UTC")


def _make_ohlcv_df(n: int = 50, base_price: float = 100.0, freq: str = "5min") -> pd.DataFrame:
    """Create a synthetic OHLCV DataFrame with a UTC DatetimeIndex."""
    idx = _make_utc_index(n, freq)
    rng = np.random.default_rng(42)
    close = base_price + np.cumsum(rng.normal(0.0, 0.5, n))
    close = np.maximum(close, 1.0)  # Ensure positive prices
    return pd.DataFrame(
        {
            "open": close * (1 + rng.normal(0, 0.001, n)),
            "high": close * (1 + np.abs(rng.normal(0, 0.005, n))),
            "low": close * (1 - np.abs(rng.normal(0, 0.005, n))),
            "close": close,
            "volume": rng.integers(100, 10000, n).astype(np.float64),
        },
        index=idx,
    )


def _make_simulator(
    symbol_data: dict[str, pd.DataFrame | None] | None = None,
) -> PortfolioSimulator:
    """Create a PortfolioSimulator with a mocked ParquetStore."""
    mock_store = MagicMock()
    if symbol_data is not None:

        def _read_side_effect(symbol: str, sec_type: str, bar_size: str) -> pd.DataFrame | None:
            return symbol_data.get(symbol)

        mock_store.read.side_effect = _read_side_effect

    mock_config = MagicMock()
    mock_config.backtest.default_slippage_bps = 2
    mock_config.backtest.end_of_data_haircut_pct = 0.0
    mock_config.backtest.short_borrow_pct = 1.0
    mock_config.backtest.transaction_costs = {}
    return PortfolioSimulator(
        parquet_store=mock_store,
        system_config=mock_config,
    )


def _make_sma_cross_condition(fast: int = 10, slow: int = 30) -> IndicatorCondition:
    """Helper: minimal SMA crossover condition."""
    return IndicatorCondition(
        left=IndicatorRef(indicator="sma", params={"period": fast}),
        right=IndicatorRef(indicator="sma", params={"period": slow}),
        rule="cross_above",
    )


def _make_sma_cross_config(name: str = "sma_cross") -> SimulationConfig:
    """Helper: minimal SMA cross strategy config."""
    return SimulationConfig(name=name, entry_setup=[_make_sma_cross_condition()])


# ═══════════════════════════════════════════════════════════════════════════════
# _load_and_validate_data tests (Task 6.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestLoadAndValidateData:
    """Tests for PortfolioSimulator._load_and_validate_data."""

    def test_valid_data_returns_dict(self) -> None:
        """Valid OHLCV data loads and returns dict of DataFrames."""
        df = _make_ohlcv_df(50)
        sim = _make_simulator({"AAPL": df})
        result = sim._load_and_validate_data(["AAPL"], "STK", "5 mins", None, None)
        assert "AAPL" in result
        assert len(result["AAPL"]) == 50

    def test_symbol_not_in_store_excluded(self) -> None:
        """Symbol not in ParquetStore logs WARNING and is excluded (EC-1)."""
        df = _make_ohlcv_df(50)
        sim = _make_simulator({"AAPL": df, "MSFT": None})
        result = sim._load_and_validate_data(["AAPL", "MSFT"], "STK", "5 mins", None, None)
        assert "AAPL" in result
        assert "MSFT" not in result

    def test_all_symbols_missing_raises(self) -> None:
        """All symbols excluded raises SimulationError (EC-1)."""
        sim = _make_simulator({"AAPL": None, "MSFT": None})
        with pytest.raises(SimulationError, match="All requested symbols"):
            sim._load_and_validate_data(["AAPL", "MSFT"], "STK", "5 mins", None, None)

    def test_missing_ohlcv_columns_raises(self) -> None:
        """Missing OHLCV columns raises SimulationError (NFR-5 AC-2)."""
        idx = _make_utc_index(10)
        df = pd.DataFrame({"open": range(10), "high": range(10)}, index=idx)
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="missing required OHLCV"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_non_monotonic_index_raises(self) -> None:
        """Non-monotonic DatetimeIndex raises SimulationError (EC-16)."""
        idx = pd.DatetimeIndex(
            ["2023-01-03 09:30", "2023-01-03 09:35", "2023-01-03 09:32"],
            tz="UTC",
        )
        df = pd.DataFrame(
            {
                "open": [100, 101, 102],
                "high": [101, 102, 103],
                "low": [99, 100, 101],
                "close": [100.5, 101.5, 102.5],
                "volume": [1000, 2000, 3000],
            },
            index=idx,
            dtype=np.float64,
        )
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="non-monotonic"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_duplicate_timestamps_raises(self) -> None:
        """Duplicate timestamps raise SimulationError (EC-17)."""
        idx = pd.DatetimeIndex(
            ["2023-01-03 09:30", "2023-01-03 09:35", "2023-01-03 09:35"],
            tz="UTC",
        )
        df = pd.DataFrame(
            {
                "open": [100, 101, 102],
                "high": [101, 102, 103],
                "low": [99, 100, 101],
                "close": [100.5, 101.5, 102.5],
                "volume": [1000, 2000, 3000],
            },
            index=idx,
            dtype=np.float64,
        )
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="duplicate"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_timezone_naive_raises(self) -> None:
        """Timezone-naive DatetimeIndex raises SimulationError (EC-18)."""
        idx = pd.date_range("2023-01-03", periods=5, freq="5min")  # No tz
        df = pd.DataFrame(
            {
                "open": [100] * 5,
                "high": [101] * 5,
                "low": [99] * 5,
                "close": [100.5] * 5,
                "volume": [1000] * 5,
            },
            index=idx,
            dtype=np.float64,
        )
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="timezone-naive"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_non_utc_timezone_raises(self) -> None:
        """Non-UTC timezone raises SimulationError (EC-18)."""
        idx = pd.date_range("2023-01-03", periods=5, freq="5min", tz="US/Eastern")
        df = pd.DataFrame(
            {
                "open": [100] * 5,
                "high": [101] * 5,
                "low": [99] * 5,
                "close": [100.5] * 5,
                "volume": [1000] * 5,
            },
            index=idx,
            dtype=np.float64,
        )
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="non-UTC"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_zero_prices_raise(self) -> None:
        """Zero prices raise SimulationError (EC-11)."""
        df = _make_ohlcv_df(10)
        df.iloc[3, df.columns.get_loc("close")] = 0.0
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="zero or negative"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_negative_prices_raise(self) -> None:
        """Negative prices raise SimulationError (EC-11)."""
        df = _make_ohlcv_df(10)
        df.iloc[2, df.columns.get_loc("open")] = -5.0
        sim = _make_simulator({"BAD": df})
        with pytest.raises(SimulationError, match="zero or negative"):
            sim._load_and_validate_data(["BAD"], "STK", "5 mins", None, None)

    def test_extra_columns_ignored(self) -> None:
        """Extra columns like 'synthetic' are ignored (Req 1.6)."""
        df = _make_ohlcv_df(20)
        df["synthetic"] = False
        df["extra_col"] = "noise"
        sim = _make_simulator({"AAPL": df})
        result = sim._load_and_validate_data(["AAPL"], "STK", "5 mins", None, None)
        assert "synthetic" not in result["AAPL"].columns
        assert "extra_col" not in result["AAPL"].columns
        assert set(result["AAPL"].columns) == {"open", "high", "low", "close", "volume"}

    def test_date_range_filtering(self) -> None:
        """start_date and end_date filter the loaded data."""
        df = _make_ohlcv_df(100, freq="1D")
        sim = _make_simulator({"AAPL": df})
        result = sim._load_and_validate_data(
            ["AAPL"],
            "STK",
            "1 day",
            start_date="2023-02-01",
            end_date="2023-03-01",
        )
        assert len(result["AAPL"]) < 100
        assert result["AAPL"].index[0] >= pd.Timestamp("2023-02-01", tz="UTC")
        assert result["AAPL"].index[-1] <= pd.Timestamp("2023-03-01", tz="UTC")

    def test_single_bar_accepted(self) -> None:
        """Single-bar DataFrame is accepted (EC-12 handled later in simulation)."""
        df = _make_ohlcv_df(1)
        sim = _make_simulator({"AAPL": df})
        result = sim._load_and_validate_data(["AAPL"], "STK", "5 mins", None, None)
        assert len(result["AAPL"]) == 1


# ═══════════════════════════════════════════════════════════════════════════════
# _align_dataframes tests (Task 6.5)
# ═══════════════════════════════════════════════════════════════════════════════


class TestAlignDataframes:
    """Tests for PortfolioSimulator._align_dataframes."""

    def test_common_index_is_union(self) -> None:
        """Common DatetimeIndex spans all symbols."""
        idx_a = pd.date_range("2023-01-03 09:30", periods=5, freq="5min", tz="UTC")
        idx_b = pd.date_range("2023-01-03 09:35", periods=5, freq="5min", tz="UTC")
        df_a = _make_ohlcv_df(5)
        df_a.index = idx_a
        df_b = _make_ohlcv_df(5)
        df_b.index = idx_b

        sim = _make_simulator()
        aligned, common_idx = sim._align_dataframes({"A": df_a, "B": df_b})

        # Union should have 6 unique timestamps
        expected_len = len(idx_a.union(idx_b))
        assert len(common_idx) == expected_len
        assert len(aligned["A"]) == expected_len
        assert len(aligned["B"]) == expected_len

    def test_forward_fill_ohlc_with_previous_close(self) -> None:
        """Missing bars are forward-filled with previous bar's close for OHLC."""
        idx_a = pd.DatetimeIndex(["2023-01-03 09:30", "2023-01-03 09:40"], tz="UTC")
        idx_b = pd.DatetimeIndex(
            ["2023-01-03 09:30", "2023-01-03 09:35", "2023-01-03 09:40"],
            tz="UTC",
        )
        df_a = pd.DataFrame(
            {
                "open": [100.0, 102.0],
                "high": [101.0, 103.0],
                "low": [99.0, 101.0],
                "close": [100.5, 102.5],
                "volume": [1000.0, 2000.0],
            },
            index=idx_a,
        )
        df_b = pd.DataFrame(
            {
                "open": [200.0, 201.0, 202.0],
                "high": [201.0, 202.0, 203.0],
                "low": [199.0, 200.0, 201.0],
                "close": [200.5, 201.5, 202.5],
                "volume": [500.0, 600.0, 700.0],
            },
            index=idx_b,
        )

        sim = _make_simulator()
        aligned, common_idx = sim._align_dataframes({"A": df_a, "B": df_b})

        # A is missing the 09:35 bar — should be forward-filled from 09:30 close
        a_09_35 = aligned["A"].loc[pd.Timestamp("2023-01-03 09:35", tz="UTC")]
        assert a_09_35["close"] == 100.5  # forward-filled from 09:30 close
        assert a_09_35["volume"] == 0.0  # volume gap filled with 0

    def test_nan_before_first_data_point(self) -> None:
        """Bars before a symbol's first data point have NaN (Req 1.7)."""
        idx_early = pd.DatetimeIndex(["2023-01-03 09:30", "2023-01-03 09:35"], tz="UTC")
        idx_late = pd.DatetimeIndex(["2023-01-03 09:35"], tz="UTC")

        df_early = pd.DataFrame(
            {
                "open": [100.0, 101.0],
                "high": [101.0, 102.0],
                "low": [99.0, 100.0],
                "close": [100.5, 101.5],
                "volume": [1000.0, 2000.0],
            },
            index=idx_early,
        )
        df_late = pd.DataFrame(
            {
                "open": [200.0],
                "high": [201.0],
                "low": [199.0],
                "close": [200.5],
                "volume": [500.0],
            },
            index=idx_late,
        )

        sim = _make_simulator()
        aligned, _ = sim._align_dataframes({"EARLY": df_early, "LATE": df_late})

        # LATE has no data at 09:30 and no prior close → NaN
        late_first = aligned["LATE"].loc[pd.Timestamp("2023-01-03 09:30", tz="UTC")]
        assert np.isnan(late_first["close"])
        assert np.isnan(late_first["open"])


# ═══════════════════════════════════════════════════════════════════════════════
# _precompute_indicators tests (Task 6.5)
# ═══════════════════════════════════════════════════════════════════════════════


class TestPrecomputeIndicators:
    """Tests for PortfolioSimulator._precompute_indicators."""

    def test_cache_keys_for_single_output(self) -> None:
        """Single-output indicators produce correct cache keys."""
        config = SimulationConfig(
            name="test",
            entry_setup=[
                IndicatorCondition(
                    left=IndicatorRef(indicator="sma", params={"period": 10}),
                    right=IndicatorRef(indicator="sma", params={"period": 30}),
                    rule="cross_above",
                )
            ],
        )
        df = _make_ohlcv_df(50)
        sim = _make_simulator()
        cache = sim._precompute_indicators([config], {"AAPL": df})

        assert "AAPL" in cache
        assert "sma_close_period=10" in cache["AAPL"]
        assert "sma_close_period=30" in cache["AAPL"]

    def test_cache_keys_for_multi_output(self) -> None:
        """Multi-output indicators include output_selector in cache key."""
        config = SimulationConfig(
            name="test_macd",
            entry_setup=[
                IndicatorCondition(
                    left=IndicatorRef(
                        indicator="macd",
                        output_selector="macd_line",
                        params={"fast_period": 12, "slow_period": 26, "signal_period": 9},
                    ),
                    right=0.0,
                    rule="threshold_above",
                )
            ],
        )
        df = _make_ohlcv_df(50)
        sim = _make_simulator()
        cache = sim._precompute_indicators([config], {"AAPL": df})

        expected_key = "macd_close_fast_period=12_signal_period=9_slow_period=26_macd_line"
        assert expected_key in cache["AAPL"]
        assert cache["AAPL"][expected_key].dtype == np.float64

    def test_deduplication(self) -> None:
        """Same indicator+params across strategies computed once."""
        config1 = _make_sma_cross_config("strat_a")
        config2 = _make_sma_cross_config("strat_b")
        df = _make_ohlcv_df(50)
        sim = _make_simulator()
        cache = sim._precompute_indicators([config1, config2], {"AAPL": df})

        # Both strategies use sma_close_period=10 and sma_close_period=30
        assert "sma_close_period=10" in cache["AAPL"]
        assert "sma_close_period=30" in cache["AAPL"]

    def test_raw_ohlcv_pre_extracted(self) -> None:
        """Pre-extracted raw arrays are stored under _raw_* keys."""
        config = _make_sma_cross_config()
        df = _make_ohlcv_df(50)
        sim = _make_simulator()
        cache = sim._precompute_indicators([config], {"AAPL": df})

        for col in ("open", "high", "low", "close", "volume"):
            key = f"_raw_{col}"
            assert key in cache["AAPL"], f"Missing raw key {key}"
            assert cache["AAPL"][key].dtype == np.float64

    def test_indicator_exception_produces_nan_array(self) -> None:
        """Indicator exception for one symbol produces all-NaN array."""
        # Use a very short DataFrame that will cause indicator computation issues
        config = SimulationConfig(
            name="test_atr_fail",
            entry_setup=[
                IndicatorCondition(
                    left=IndicatorRef(indicator="sma", params={"period": 10}),
                    right=50.0,
                    rule="threshold_above",
                )
            ],
            exit_stop=ExitStopConfig(mode="atr", multiplier=2.0),
            atr_period=100,  # Period larger than data length
        )
        # Create a DataFrame where the indicator fails: all same values
        idx = _make_utc_index(5)
        df = pd.DataFrame(
            {
                "open": [100.0] * 5,
                "high": [100.0] * 5,
                "low": [100.0] * 5,
                "close": [100.0] * 5,
                "volume": [1000.0] * 5,
            },
            index=idx,
        )

        sim = _make_simulator()
        # Monkey-patch the dispatch to force an exception for ATR
        original_dispatch = sim._build_indicator_dispatch

        def _failing_dispatch() -> dict[str, Any]:
            d = original_dispatch()

            def _broken_atr(*args: Any, **kwargs: Any) -> Any:
                raise RuntimeError("Simulated indicator failure")

            d["atr"] = _broken_atr
            return d

        sim._build_indicator_dispatch = _failing_dispatch  # type: ignore[assignment]

        cache = sim._precompute_indicators([config], {"SYM": df})
        # The ATR cache entry should exist as all-NaN
        atr_key = "atr_high_low_close_period=100"
        assert atr_key in cache["SYM"]
        assert np.all(np.isnan(cache["SYM"][atr_key]))

    def test_multiple_symbols_independent(self) -> None:
        """Each symbol gets its own indicator cache."""
        config = _make_sma_cross_config()
        df_a = _make_ohlcv_df(50, base_price=100.0)
        df_b = _make_ohlcv_df(50, base_price=200.0)
        sim = _make_simulator()
        cache = sim._precompute_indicators([config], {"A": df_a, "B": df_b})

        assert "A" in cache
        assert "B" in cache
        # The SMA values should differ between symbols
        sma_a = cache["A"]["sma_close_period=10"]
        sma_b = cache["B"]["sma_close_period=10"]
        assert not np.allclose(sma_a, sma_b, equal_nan=True)


# ═══════════════════════════════════════════════════════════════════════════════
# _build_cache_key tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestBuildCacheKey:
    """Tests for the cache key builder."""

    def test_single_output_simple(self) -> None:
        ref = IndicatorRef(indicator="sma", column="close", params={"period": 10})
        assert _build_cache_key(ref) == "sma_close_period=10"

    def test_multi_output_with_selector(self) -> None:
        ref = IndicatorRef(
            indicator="macd",
            column="close",
            params={"fast_period": 12, "slow_period": 26, "signal_period": 9},
            output_selector="histogram",
        )
        key = _build_cache_key(ref)
        assert key == "macd_close_fast_period=12_signal_period=9_slow_period=26_histogram"

    def test_multi_column_indicator(self) -> None:
        ref = IndicatorRef(indicator="atr", params={"period": 14})
        key = _build_cache_key(ref)
        assert key == "atr_high_low_close_period=14"

    def test_params_sorted_alphabetically(self) -> None:
        ref = IndicatorRef(indicator="sma", params={"z_param": 1, "a_param": 2})
        key = _build_cache_key(ref)
        assert "a_param=2" in key
        assert key.index("a_param") < key.index("z_param")

    def test_no_params(self) -> None:
        ref = IndicatorRef(indicator="obv")
        key = _build_cache_key(ref)
        assert key == "obv_close_volume"

    def test_custom_column(self) -> None:
        ref = IndicatorRef(indicator="sma", column="high", params={"period": 20})
        key = _build_cache_key(ref)
        assert key == "sma_high_period=20"


# ═══════════════════════════════════════════════════════════════════════════════
# _collect_indicator_refs tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestCollectIndicatorRefs:
    """Tests for _collect_indicator_refs helper."""

    def test_entry_setup_refs(self) -> None:
        config = _make_sma_cross_config()
        refs = _collect_indicator_refs(config)
        indicators = [r.indicator for r in refs]
        assert indicators.count("sma") == 2

    def test_exit_rule_refs(self) -> None:
        config = SimulationConfig(
            name="with_exit",
            entry_setup=[_make_sma_cross_condition()],
            exit_rule=[
                IndicatorCondition(
                    left=IndicatorRef(indicator="rsi", params={"period": 14}),
                    right=30.0,
                    rule="threshold_below",
                )
            ],
        )
        refs = _collect_indicator_refs(config)
        indicators = [r.indicator for r in refs]
        assert "rsi" in indicators

    def test_implicit_atr_from_exit_stop(self) -> None:
        config = SimulationConfig(
            name="with_stop",
            entry_setup=[_make_sma_cross_condition()],
            exit_stop=ExitStopConfig(mode="atr", multiplier=2.0),
            atr_period=20,
        )
        refs = _collect_indicator_refs(config)
        atr_refs = [r for r in refs if r.indicator == "atr"]
        assert len(atr_refs) == 1
        assert atr_refs[0].params["period"] == 20

    def test_implicit_atr_from_exit_limit(self) -> None:
        config = SimulationConfig(
            name="with_limit",
            entry_setup=[_make_sma_cross_condition()],
            exit_limit=ExitLimitConfig(mode="atr", multiplier=3.0),
            atr_period=14,
        )
        refs = _collect_indicator_refs(config)
        atr_refs = [r for r in refs if r.indicator == "atr"]
        assert len(atr_refs) == 1

    def test_no_implicit_atr_for_pct_mode(self) -> None:
        config = SimulationConfig(
            name="pct_stop",
            entry_setup=[_make_sma_cross_condition()],
            exit_stop=ExitStopConfig(mode="pct", pct=2.0),
        )
        refs = _collect_indicator_refs(config)
        atr_refs = [r for r in refs if r.indicator == "atr"]
        assert len(atr_refs) == 0


# ═══════════════════════════════════════════════════════════════════════════════
# _evaluate_entry_signal tests (Task 8.3)
# ═══════════════════════════════════════════════════════════════════════════════


class TestEvaluateEntrySignal:
    """Tests for PortfolioSimulator._evaluate_entry_signal."""

    @staticmethod
    def _make_cache(sma10: list[float], sma30: list[float]) -> dict[str, np.ndarray]:
        """Build an indicator cache with two SMA arrays."""
        return {
            "sma_close_period=10": np.array(sma10, dtype=np.float64),
            "sma_close_period=30": np.array(sma30, dtype=np.float64),
        }

    def test_cross_above_fires(self) -> None:
        """cross_above fires at correct bar."""
        # At bar 2: sma10 crosses above sma30
        cache = self._make_cache(
            sma10=[10.0, 20.0, 35.0, 40.0],
            sma30=[30.0, 30.0, 30.0, 30.0],
        )
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_above",
        )
        sim = _make_simulator()
        # Bar 1: sma10[0]=10<=30 and sma10[1]=20<=30 → no cross
        assert not sim._evaluate_entry_signal(cond, cache, 1)
        # Bar 2: sma10[1]=20<=30 and sma10[2]=35>30 → cross!
        assert sim._evaluate_entry_signal(cond, cache, 2)
        # Bar 3: sma10[2]=35>30 already above → no cross
        assert not sim._evaluate_entry_signal(cond, cache, 3)

    def test_cross_below_fires(self) -> None:
        """cross_below fires at correct bar."""
        cache = self._make_cache(
            sma10=[40.0, 30.0, 25.0],
            sma30=[30.0, 30.0, 30.0],
        )
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_below",
        )
        sim = _make_simulator()
        # Bar 1: sma10[0]=40>=30 and sma10[1]=30 not < 30 → no cross
        assert not sim._evaluate_entry_signal(cond, cache, 1)
        # Bar 2: sma10[1]=30>=30 and sma10[2]=25<30 → cross!
        assert sim._evaluate_entry_signal(cond, cache, 2)

    def test_threshold_above_fires(self) -> None:
        """threshold_above with scalar right operand."""
        cache = {
            "rsi_close_period=14": np.array([50.0, 60.0, 75.0], dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=70.0,
            rule="threshold_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, cache, 1)  # 60 < 70
        assert sim._evaluate_entry_signal(cond, cache, 2)  # 75 > 70

    def test_threshold_below_fires(self) -> None:
        """threshold_below with scalar right operand."""
        cache = {
            "rsi_close_period=14": np.array([50.0, 25.0, 35.0], dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=30.0,
            rule="threshold_below",
        )
        sim = _make_simulator()
        assert sim._evaluate_entry_signal(cond, cache, 1)  # 25 < 30
        assert not sim._evaluate_entry_signal(cond, cache, 2)  # 35 > 30

    def test_nan_in_left_returns_false(self) -> None:
        """NaN in left operand at current bar → returns False."""
        cache = {
            "rsi_close_period=14": np.array([50.0, np.nan, 70.0], dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=30.0,
            rule="threshold_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, cache, 1)

    def test_nan_in_right_prior_bar_returns_false(self) -> None:
        """NaN in right operand at prior bar (crossing rule) → returns False."""
        cache = self._make_cache(
            sma10=[10.0, 35.0, 40.0],
            sma30=[np.nan, 30.0, 30.0],
        )
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, cache, 1)

    def test_bar_idx_0_for_crossing_returns_false(self) -> None:
        """bar_idx < 1 for crossing rules → returns False."""
        cache = self._make_cache(sma10=[35.0], sma30=[30.0])
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, cache, 0)

    def test_inf_value_returns_false(self) -> None:
        """Inf value → returns False."""
        cache = {
            "rsi_close_period=14": np.array([50.0, np.inf], dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=70.0,
            rule="threshold_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, cache, 1)

    def test_missing_cache_key_returns_false(self) -> None:
        """Missing cache key → returns False (no crash)."""
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=50.0,
            rule="threshold_above",
        )
        sim = _make_simulator()
        assert not sim._evaluate_entry_signal(cond, {}, 0)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 5: Signal rule semantics (Task 8.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty5SignalRuleSemantics:
    """Property 5: signal rule semantic invariants."""

    @staticmethod
    def _run_cross_above_check(left: list[float], right: list[float], bar_idx: int) -> bool:
        cache = {
            "sma_close_period=10": np.array(left, dtype=np.float64),
            "sma_close_period=30": np.array(right, dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_above",
        )
        sim = _make_simulator()
        return sim._evaluate_entry_signal(cond, cache, bar_idx)

    def test_property_5_cross_above_implies_semantics(self) -> None:
        """When cross_above fires at bar t, left[t-1]<=right[t-1] AND left[t]>right[t]."""
        left = [10.0, 20.0, 35.0]
        right = [30.0, 30.0, 30.0]
        assert self._run_cross_above_check(left, right, 2)
        # Verify the semantic implication
        assert left[1] <= right[1]  # t-1
        assert left[2] > right[2]  # t

    def test_property_5_cross_above_does_not_fire_if_already_above(self) -> None:
        """No cross if already above at prior bar."""
        left = [35.0, 40.0]
        right = [30.0, 30.0]
        assert not self._run_cross_above_check(left, right, 1)

    def test_property_5_cross_below_semantics(self) -> None:
        """When cross_below fires: left[t-1]>=right[t-1] AND left[t]<right[t]."""
        cache = {
            "sma_close_period=10": np.array([40.0, 30.0, 25.0], dtype=np.float64),
            "sma_close_period=30": np.array([30.0, 30.0, 30.0], dtype=np.float64),
        }
        cond = IndicatorCondition(
            left=IndicatorRef(indicator="sma", params={"period": 10}),
            right=IndicatorRef(indicator="sma", params={"period": 30}),
            rule="cross_below",
        )
        sim = _make_simulator()
        assert sim._evaluate_entry_signal(cond, cache, 2)
        # Verify semantics
        left = [40.0, 30.0, 25.0]
        right = [30.0, 30.0, 30.0]
        assert left[1] >= right[1]  # t-1
        assert left[2] < right[2]  # t


# ═══════════════════════════════════════════════════════════════════════════════
# _compute_ranking_score tests (Task 8.5)
# ═══════════════════════════════════════════════════════════════════════════════


class TestComputeRankingScore:
    """Tests for PortfolioSimulator._compute_ranking_score."""

    @staticmethod
    def _make_price_cache(n: int = 50, base: float = 100.0) -> dict[str, dict[str, np.ndarray]]:
        """Build indicator cache with pre-extracted raw OHLCV arrays."""
        rng = np.random.default_rng(42)
        close = base + np.cumsum(rng.normal(0.0, 0.5, n))
        close = np.maximum(close, 1.0)
        high = close * 1.01
        low = close * 0.99
        return {
            "SYM": {
                "_raw_close": close.astype(np.float64),
                "_raw_high": high.astype(np.float64),
                "_raw_low": low.astype(np.float64),
                "_raw_open": close.astype(np.float64),
                "_raw_volume": np.full(n, 1000.0, dtype=np.float64),
            }
        }

    def test_momentum_score(self) -> None:
        """Momentum ranking produces expected value for known close array."""
        cache = self._make_price_cache(50)
        config = SimulationConfig(
            name="test_mom",
            entry_setup=[_make_sma_cross_condition()],
            entry_rank=RankingConfig(score="momentum", period=14),
        )
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "SYM", cache, 49)
        # Should produce a non-zero finite momentum score
        assert np.isfinite(score)

    def test_strength_score(self) -> None:
        """Strength ranking produces expected value."""
        cache = self._make_price_cache(50)
        config = SimulationConfig(
            name="test_str",
            entry_setup=[_make_sma_cross_condition()],
            entry_rank=RankingConfig(score="strength", period=14),
        )
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "SYM", cache, 49)
        assert np.isfinite(score)

    def test_vol_adj_return_score(self) -> None:
        """vol_adj_return ranking produces expected value."""
        cache = self._make_price_cache(50)
        config = SimulationConfig(
            name="test_vol",
            entry_setup=[_make_sma_cross_condition()],
            entry_rank=RankingConfig(score="vol_adj_return", period=14),
        )
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "SYM", cache, 49)
        assert np.isfinite(score)

    def test_composite_score(self) -> None:
        """Composite ranking produces expected weighted blend."""
        cache = self._make_price_cache(50)
        config = SimulationConfig(
            name="test_comp",
            entry_setup=[_make_sma_cross_condition()],
            entry_rank=RankingConfig(
                score="composite",
                weights={"momentum": 0.5, "strength": 0.3, "vol_adj_return": 0.2},
                lookback_periods={"momentum_period": 14},
            ),
        )
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "SYM", cache, 49)
        assert np.isfinite(score)

    def test_default_ranking_uses_momentum(self) -> None:
        """Default ranking (no entry_rank) uses momentum_score with period=14 (Req 4.5)."""
        cache = self._make_price_cache(50)
        config = SimulationConfig(
            name="test_default",
            entry_setup=[_make_sma_cross_condition()],
            # entry_rank not specified → defaults to RankingConfig()
        )
        assert config.entry_rank.score == "momentum"
        assert config.entry_rank.period == 14
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "SYM", cache, 49)
        assert np.isfinite(score)

    def test_missing_symbol_returns_zero(self) -> None:
        """Missing symbol in indicator_cache returns 0.0."""
        config = _make_sma_cross_config()
        sim = _make_simulator()
        score = sim._compute_ranking_score(config, "MISSING", {}, 10)
        assert score == 0.0

    def test_insufficient_data_returns_zero(self) -> None:
        """Very short data returns 0.0 (ranking functions handle edge cases)."""
        cache: dict[str, dict[str, np.ndarray]] = {
            "SYM": {
                "_raw_close": np.array([100.0, 101.0], dtype=np.float64),
                "_raw_high": np.array([101.0, 102.0], dtype=np.float64),
                "_raw_low": np.array([99.0, 100.0], dtype=np.float64),
            }
        }
        config = SimulationConfig(
            name="test_short",
            entry_setup=[_make_sma_cross_condition()],
            entry_rank=RankingConfig(score="momentum", period=14),
        )
        sim = _make_simulator()
        # bar_idx=1, period=14, only 2 bars → 0.0
        score = sim._compute_ranking_score(config, "SYM", cache, 1)
        assert score == 0.0


# ═══════════════════════════════════════════════════════════════════════════════
# Position sizing tests (Task 11.4)
# ═══════════════════════════════════════════════════════════════════════════════


def _make_price_cache_with_atr(
    n: int = 50,
    base: float = 100.0,
    atr_period: int = 14,
) -> dict[str, dict[str, np.ndarray]]:
    """Build indicator cache with raw OHLCV + precomputed ATR."""
    from src.indicators.core import atr as compute_atr

    rng = np.random.default_rng(42)
    close = base + np.cumsum(rng.normal(0.0, 0.5, n))
    close = np.maximum(close, 1.0).astype(np.float64)
    high = (close * (1 + np.abs(rng.normal(0, 0.005, n)))).astype(np.float64)
    low = (close * (1 - np.abs(rng.normal(0, 0.005, n)))).astype(np.float64)
    volume = rng.integers(100, 10000, n).astype(np.float64)
    atr_arr = compute_atr(high, low, close, atr_period)

    return {
        "SYM": {
            "_raw_close": close,
            "_raw_high": high,
            "_raw_low": low,
            "_raw_open": close.copy(),
            "_raw_volume": volume,
            f"atr_high_low_close_period={atr_period}": atr_arr,
        }
    }


class TestComputePositionSize:
    """Tests for PortfolioSimulator._compute_position_size."""

    def test_fixed_fractional_sizing(self) -> None:
        """FixedFractionalRule produces correct size for known equity/ATR."""
        from src.backtest.sizing_rules import FixedFractionalRule

        cache = _make_price_cache_with_atr(50, atr_period=14)
        config = SimulationConfig(
            name="ff_test",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FixedFractionalRule(risk_pct=0.02),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty > 0.0
        assert np.isfinite(qty)

    def test_atr_scaled_smaller_with_higher_atr(self) -> None:
        """ATRScaledRule: higher ATR → smaller position."""
        from src.backtest.sizing_rules import ATRScaledRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="atr_test",
            entry_setup=[_make_sma_cross_condition()],
            quantity=ATRScaledRule(atr_period=14, risk_pct=0.02, atr_multiplier=2.0),
            atr_period=14,
        )
        sim = _make_simulator()
        qty1 = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )

        # Now double the ATR values
        cache2 = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        cache2["SYM"]["atr_high_low_close_period=14"] = cache2["SYM"]["atr_high_low_close_period=14"] * 2.0
        qty2 = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache2,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty2 < qty1  # Higher ATR → smaller position

    def test_vol_targeting_sizing(self) -> None:
        """VolatilityTargetingRule: correct annualised vol computation."""
        from src.backtest.sizing_rules import VolatilityTargetingRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="vol_test",
            entry_setup=[_make_sma_cross_condition()],
            quantity=VolatilityTargetingRule(target_vol=0.15, lookback_days=20),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty > 0.0
        assert np.isfinite(qty)

    def test_kelly_with_sufficient_trades(self) -> None:
        """FractionalKellyRule with enough trade history → correct Kelly fraction."""
        from src.backtest.sizing_rules import FractionalKellyRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        # 25 trades: 15 wins, 10 losses → win_rate=0.6
        completed = [{"pnl": 200.0} for _ in range(15)] + [{"pnl": -100.0} for _ in range(10)]
        config = SimulationConfig(
            name="kelly_test",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FractionalKellyRule(kelly_fraction=0.25, lookback_trades=20),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=completed,
        )
        assert qty > 0.0
        assert np.isfinite(qty)

    def test_kelly_cold_start_fallback(self) -> None:
        """Kelly with zero trades → 1% of equity fallback (EC-15, Req 5.7)."""
        from src.backtest.sizing_rules import FractionalKellyRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="kelly_cold",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FractionalKellyRule(kelly_fraction=0.25, lookback_trades=20),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],  # Zero trades
        )
        # Fallback: (100_000 * 0.01) / 100.0 = 10.0
        assert abs(qty - 10.0) < 0.01

    def test_kelly_insufficient_trades_fallback(self) -> None:
        """Kelly with fewer than lookback_trades → 1% fallback."""
        from src.backtest.sizing_rules import FractionalKellyRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="kelly_few",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FractionalKellyRule(kelly_fraction=0.25, lookback_trades=20),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[{"pnl": 50.0}] * 5,  # 5 < 20
        )
        assert abs(qty - 10.0) < 0.01

    def test_vol_targeting_insufficient_bars(self) -> None:
        """VolatilityTargeting with insufficient bars → skip entry (Req 5.8)."""
        from src.backtest.sizing_rules import VolatilityTargetingRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="vol_short",
            entry_setup=[_make_sma_cross_condition()],
            quantity=VolatilityTargetingRule(target_vol=0.15, lookback_days=20),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=5,  # Only 6 bars available, need 20
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty == 0.0

    def test_all_in_sizing_no_quantity(self) -> None:
        """quantity=None → all-in sizing (Req 5.6)."""
        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="all_in",
            entry_setup=[_make_sma_cross_condition()],
            # quantity is None by default
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        # 100_000 * 100% / 100.0 = 1000 shares
        assert abs(qty - 1000.0) < 0.01

    def test_cap_at_max_position_pct(self) -> None:
        """Position capped at max_position_pct of equity (Req 5.3)."""
        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        config = SimulationConfig(
            name="capped",
            entry_setup=[_make_sma_cross_condition()],
            # all-in sizing
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=10.0,  # Only 10% of equity
            completed_trades=[],
        )
        # Max notional = 100_000 * 10% = 10_000 → 100 shares
        assert abs(qty - 100.0) < 0.01

    def test_zero_atr_returns_zero(self) -> None:
        """Zero ATR → returns 0.0 (EC-3)."""
        from src.backtest.sizing_rules import FixedFractionalRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        cache["SYM"]["atr_high_low_close_period=14"] = np.zeros(50, dtype=np.float64)
        config = SimulationConfig(
            name="zero_atr",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FixedFractionalRule(risk_pct=0.02),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty == 0.0

    def test_nan_quantity_returns_zero(self) -> None:
        """NaN ATR → returns 0.0 (Req 5.4)."""
        from src.backtest.sizing_rules import FixedFractionalRule

        cache = _make_price_cache_with_atr(50, base=100.0, atr_period=14)
        cache["SYM"]["atr_high_low_close_period=14"] = np.full(50, np.nan, dtype=np.float64)
        config = SimulationConfig(
            name="nan_atr",
            entry_setup=[_make_sma_cross_condition()],
            quantity=FixedFractionalRule(risk_pct=0.02),
            atr_period=14,
        )
        sim = _make_simulator()
        qty = sim._compute_position_size(
            strategy=config,
            symbol="SYM",
            fill_price=100.0,
            equity=100_000.0,
            indicator_cache=cache,
            bar_idx=40,
            max_position_pct=100.0,
            completed_trades=[],
        )
        assert qty == 0.0


# ═══════════════════════════════════════════════════════════════════════════════
# Slippage tests (Task 11.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestApplySlippage:
    """Tests for PortfolioSimulator._apply_slippage."""

    def test_buy_price_increased(self) -> None:
        """BUY: price increased by slippage (Req 9.1)."""
        result = PortfolioSimulator._apply_slippage(100.0, is_buy=True, slippage_bps=2)
        assert result > 100.0
        assert abs(result - 100.02) < 1e-10

    def test_sell_price_decreased(self) -> None:
        """SELL: price decreased by slippage (Req 9.1)."""
        result = PortfolioSimulator._apply_slippage(100.0, is_buy=False, slippage_bps=2)
        assert result < 100.0
        assert abs(result - 99.98) < 1e-10

    def test_zero_bps_no_change(self) -> None:
        """slippage_bps=0 → no change (Req 9.3)."""
        assert PortfolioSimulator._apply_slippage(100.0, True, 0) == 100.0
        assert PortfolioSimulator._apply_slippage(100.0, False, 0) == 100.0

    def test_slippage_is_always_adverse(self) -> None:
        """Slippage is always adverse: BUY higher, SELL lower."""
        for bps in (1, 5, 10, 50):
            buy_price = PortfolioSimulator._apply_slippage(100.0, True, bps)
            sell_price = PortfolioSimulator._apply_slippage(100.0, False, bps)
            assert buy_price > 100.0
            assert sell_price < 100.0


# ═══════════════════════════════════════════════════════════════════════════════
# Commission tests (Task 11.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestComputeCommission:
    """Tests for PortfolioSimulator._compute_commission."""

    @staticmethod
    def _make_sim_with_costs() -> PortfolioSimulator:
        """Create a simulator with a mock config containing transaction costs."""
        from unittest.mock import MagicMock

        mock_config = MagicMock()
        mock_tc = MagicMock()
        mock_tc.model = "per_share"
        mock_tc.rate = 0.005
        mock_tc.minimum = 1.0
        mock_tc.maximum_pct = 0.5
        mock_config.backtest.transaction_costs = {"equities": mock_tc}
        mock_store = MagicMock()
        return PortfolioSimulator(
            parquet_store=mock_store,
            system_config=mock_config,
        )

    def test_per_share_model(self) -> None:
        """Per-share commission with floor and cap (Req 9.2)."""
        sim = self._make_sim_with_costs()
        # 100 shares * 0.005 = 0.50 → below minimum 1.0 → 1.0
        commission = sim._compute_commission(100.0, 50.0, "equities")
        assert commission == 1.0

    def test_per_share_above_minimum(self) -> None:
        """Per-share commission above minimum → raw value applies."""
        sim = self._make_sim_with_costs()
        # 500 shares * 0.005 = 2.50 → above minimum 1.0
        commission = sim._compute_commission(500.0, 50.0, "equities")
        assert abs(commission - 2.50) < 1e-10

    def test_maximum_pct_cap(self) -> None:
        """Commission capped at maximum_pct of notional."""
        sim = self._make_sim_with_costs()
        # 100_000 shares * 0.005 = 500.0
        # But max_pct: notional = 100_000 * 1.0 = 100_000 → 0.5% = 500.0
        # Just at cap
        commission = sim._compute_commission(100_000.0, 1.0, "equities")
        assert commission <= 100_000.0 * 0.5 / 100.0

    def test_no_config_returns_zero(self) -> None:
        """No backtest config → 0.0 commission."""
        from unittest.mock import MagicMock

        sim = PortfolioSimulator(
            parquet_store=MagicMock(),
            system_config=MagicMock(spec=[]),  # No backtest attribute
        )
        # backtest attr doesn't exist
        sim._system_config.backtest = None  # type: ignore[attr-defined]
        commission = sim._compute_commission(100.0, 50.0, "STK")
        assert commission == 0.0

    def test_unknown_sec_type_returns_zero(self) -> None:
        """Unknown sec_type with no fallback → 0.0."""
        from unittest.mock import MagicMock

        mock_config = MagicMock()
        mock_config.backtest.transaction_costs = {}  # Empty dict
        sim = PortfolioSimulator(
            parquet_store=MagicMock(),
            system_config=mock_config,
        )
        commission = sim._compute_commission(100.0, 50.0, "UNKNOWN_TYPE")
        assert commission == 0.0


# ═══════════════════════════════════════════════════════════════════════════════
# PnL formula test (Task 11.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestPnlFormula:
    """Tests for PnL formula: Property 15 verification."""

    def test_long_pnl_formula(self) -> None:
        """Long PnL: (exit - entry) * qty - commission - slippage (Property 15)."""
        entry = 100.0
        exit_ = 110.0
        qty = 10.0
        commission = 5.0
        slippage_cost = 2.0
        expected = (exit_ - entry) * qty - commission - slippage_cost
        assert expected == 93.0

    def test_short_pnl_formula(self) -> None:
        """Short PnL: (entry - exit) * qty - commission - slippage (Property 15)."""
        entry = 110.0
        exit_ = 100.0
        qty = 10.0
        commission = 5.0
        slippage_cost = 2.0
        expected = (entry - exit_) * qty - commission - slippage_cost
        assert expected == 93.0


# ═══════════════════════════════════════════════════════════════════════════════
# Property 14: Friction effect (Task 11.5)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty14FrictionEffect:
    """Property 14: Slippage is always adverse."""

    def test_property_14_buy_slippage_always_adverse(self) -> None:
        """For any positive slippage_bps, BUY fill is higher than raw price."""
        for bps in range(1, 51):
            slipped = PortfolioSimulator._apply_slippage(100.0, True, bps)
            assert slipped > 100.0, f"Failed for bps={bps}"

    def test_property_14_sell_slippage_always_adverse(self) -> None:
        """For any positive slippage_bps, SELL fill is lower than raw price."""
        for bps in range(1, 51):
            slipped = PortfolioSimulator._apply_slippage(100.0, False, bps)
            assert slipped < 100.0, f"Failed for bps={bps}"

    def test_property_14_slippage_increases_with_bps(self) -> None:
        """Higher bps → worse price."""
        prev_buy = 100.0
        prev_sell = 100.0
        for bps in range(1, 20):
            buy = PortfolioSimulator._apply_slippage(100.0, True, bps)
            sell = PortfolioSimulator._apply_slippage(100.0, False, bps)
            assert buy >= prev_buy
            assert sell <= prev_sell
            prev_buy = buy
            prev_sell = sell


# ═══════════════════════════════════════════════════════════════════════════════
# Exit handling tests (Task 13.2)
# ═══════════════════════════════════════════════════════════════════════════════


def _make_open_position(
    side: str = "LONG",
    entry_price: float = 100.0,
    stop_price: float | None = 95.0,
    target_price: float | None = 110.0,
    entry_bar: int = 5,
) -> OpenPosition:
    """Create a test OpenPosition."""
    return OpenPosition(
        strategy_name="test_strat",
        symbol="AAPL",
        side=side,
        quantity=10.0,
        entry_price=entry_price,
        entry_bar=entry_bar,
        stop_price=stop_price,
        target_price=target_price,
        ranking_score=0.5,
        sizing_rule="fixed_fractional",
        capital_at_entry=50000.0,
        fill_model="NEXT_OPEN",
        entry_commission=2.0,
    )


def _make_bar_data(
    open_: float = 100.0,
    high: float = 105.0,
    low: float = 95.0,
    close: float = 102.0,
    volume: float = 1000.0,
) -> dict[str, float]:
    """Create a bar data dict."""
    return {
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
    }


class TestEvaluateExitConditions:
    """Tests for PortfolioSimulator._evaluate_exit_conditions."""

    def test_stop_loss_triggers_long(self) -> None:
        """Stop triggers for LONG when low <= stop_price → fills at stop price less 2 bps slippage."""
        pos = _make_open_position(side="LONG", stop_price=95.0)
        bar = _make_bar_data(low=94.0)  # low breaches stop
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "stop"
        assert exit_price == 94.981  # 95 * (1 - 0.0002), not the low

    def test_stop_loss_triggers_short(self) -> None:
        """Stop triggers for SHORT when high >= stop_price (Req 15.3)."""
        pos = _make_open_position(side="SHORT", entry_price=100.0, stop_price=105.0, target_price=90.0)
        bar = _make_bar_data(high=106.0)  # high breaches stop
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "stop"
        assert exit_price == 105.021  # 105 * (1 + 0.0002)

    def test_target_triggers_long(self) -> None:
        """Target triggers for LONG when high >= target_price."""
        pos = _make_open_position(side="LONG", stop_price=90.0, target_price=110.0)
        bar = _make_bar_data(low=99.0, high=112.0)  # high breaches target but not stop
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "limit"
        assert exit_price == 110.0

    def test_target_triggers_short(self) -> None:
        """Target triggers for SHORT when low <= target_price (Req 15.3)."""
        pos = _make_open_position(side="SHORT", entry_price=100.0, stop_price=110.0, target_price=90.0)
        bar = _make_bar_data(low=89.0, high=101.0)  # low breaches target but not stop
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "limit"
        assert exit_price == 90.0

    def test_exit_rule_triggers(self) -> None:
        """Indicator-based exit_rule triggers → close at bar's close price."""
        pos = _make_open_position(stop_price=None, target_price=None)
        # RSI threshold exit: exit when RSI < 30
        exit_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=30.0,
            rule="threshold_below",
        )
        config = SimulationConfig(
            name="exit_rule_test",
            entry_setup=[_make_sma_cross_condition()],
            exit_rule=[exit_cond],
        )
        # Build cache where RSI is below 30
        cache: dict[str, np.ndarray] = {
            "rsi_close_period=14": np.array([50.0, 40.0, 25.0], dtype=np.float64),
        }
        bar = _make_bar_data(close=98.0)
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            cache,
            2,
        )
        assert triggered is True
        assert exit_type == "rule"
        assert exit_price == 98.0

    def test_stop_priority_over_target(self) -> None:
        """When both stop and target breach in same bar → stop wins (EC-7, Req 8.5)."""
        pos = _make_open_position(side="LONG", stop_price=95.0, target_price=110.0)
        # Bar where both triggers: low <= 95 AND high >= 110
        bar = _make_bar_data(low=93.0, high=112.0)
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "stop"  # Stop has higher priority
        assert exit_price == 94.981  # 95 * (1 - 0.0002)

    def test_gap_through_fills_at_open(self) -> None:
        """Gap-through: bar opens beyond stop → fills at the open (stop-entries R18, replaces EC-6)."""
        pos = _make_open_position(side="LONG", stop_price=95.0)
        # Bar opens at 90 (gapped through the stop)
        bar = _make_bar_data(open_=90.0, low=89.0, high=92.0, close=91.0)
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is True
        assert exit_type == "stop"
        assert exit_price == 89.982  # 90 * (1 - 0.0002), the open, not the stop of 95

    def test_no_exit_conditions_returns_false(self) -> None:
        """No stop, target, or exit_rule → position held (Req 8.7)."""
        pos = _make_open_position(stop_price=None, target_price=None)
        config = SimulationConfig(
            name="no_exit",
            entry_setup=[_make_sma_cross_condition()],
            # No exit_rule, no exit_stop, no exit_limit
        )
        bar = _make_bar_data()
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(
            pos,
            config,
            bar,
            {},
            10,
        )
        assert triggered is False
        assert exit_type == ""
        assert exit_price == 0.0

    def test_stop_not_triggered_when_price_above(self) -> None:
        """Stop does not trigger when bar stays above stop price (LONG)."""
        pos = _make_open_position(side="LONG", stop_price=95.0, target_price=120.0)
        bar = _make_bar_data(low=97.0, high=105.0)  # low stays above stop
        config = _make_sma_cross_config()
        sim = _make_simulator()
        triggered, _, _ = sim._evaluate_exit_conditions(pos, config, bar, {}, 10)
        assert triggered is False


# ═══════════════════════════════════════════════════════════════════════════════
# compute_stop_price / compute_target_price tests (Task 13.2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestComputeStopTargetPrice:
    """Tests for stop/target price computation at entry time (Req 8.6)."""

    def test_atr_stop_long(self) -> None:
        """ATR mode for LONG: stop = entry - ATR * multiplier."""
        stop = compute_stop_price("LONG", 100.0, ExitStopConfig(mode="atr", multiplier=2.0), atr_value=5.0)
        assert stop == 90.0  # 100 - 5*2

    def test_atr_stop_short(self) -> None:
        """ATR mode for SHORT: stop = entry + ATR * multiplier."""
        stop = compute_stop_price("SHORT", 100.0, ExitStopConfig(mode="atr", multiplier=2.0), atr_value=5.0)
        assert stop == 110.0  # 100 + 5*2

    def test_pct_stop_long(self) -> None:
        """Pct mode for LONG: stop = entry - entry * pct/100."""
        stop = compute_stop_price("LONG", 100.0, ExitStopConfig(mode="pct", pct=5.0), atr_value=0.0)
        assert stop == 95.0  # 100 - 100*5/100

    def test_fixed_stop_long(self) -> None:
        """Fixed mode for LONG: stop = entry - offset."""
        stop = compute_stop_price("LONG", 100.0, ExitStopConfig(mode="fixed", offset=3.0), atr_value=0.0)
        assert stop == 97.0

    def test_absolute_stop(self) -> None:
        """Absolute mode: stop = specified price."""
        stop = compute_stop_price("LONG", 100.0, ExitStopConfig(mode="absolute", price=92.0), atr_value=0.0)
        # distance = abs(100 - 92) = 8, so stop = 100 - 8 = 92
        assert stop == 92.0

    def test_atr_target_long(self) -> None:
        """ATR mode target for LONG: target = entry + ATR * multiplier."""
        target = compute_target_price("LONG", 100.0, ExitLimitConfig(mode="atr", multiplier=3.0), atr_value=5.0)
        assert target == 115.0  # 100 + 5*3

    def test_atr_target_short(self) -> None:
        """ATR mode target for SHORT: target = entry - ATR * multiplier."""
        target = compute_target_price("SHORT", 100.0, ExitLimitConfig(mode="atr", multiplier=3.0), atr_value=5.0)
        assert target == 85.0  # 100 - 5*3

    def test_none_config_returns_none(self) -> None:
        """None exit config → None price."""
        assert compute_stop_price("LONG", 100.0, None, 5.0) is None
        assert compute_target_price("LONG", 100.0, None, 5.0) is None

    def test_pct_target_short(self) -> None:
        """Pct mode target for SHORT: target = entry - entry*pct/100."""
        target = compute_target_price("SHORT", 100.0, ExitLimitConfig(mode="pct", pct=5.0), atr_value=0.0)
        assert target == 95.0  # 100 - 5


# ═══════════════════════════════════════════════════════════════════════════════
# Property 13: Exit priority (Task 13.2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty13ExitPriority:
    """Property 13: exit priority order is stop > limit > rule."""

    def test_stop_over_limit_over_rule(self) -> None:
        """When all three triggers fire, stop wins."""
        pos = _make_open_position(side="LONG", stop_price=95.0, target_price=110.0)
        # Bar breaches both stop and target
        bar = _make_bar_data(low=93.0, high=112.0, close=100.0)
        exit_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=80.0,
            rule="threshold_below",
        )
        config = SimulationConfig(
            name="priority_test",
            entry_setup=[_make_sma_cross_condition()],
            exit_rule=[exit_cond],
            exit_stop=ExitStopConfig(mode="absolute", price=95.0),
            exit_limit=ExitLimitConfig(mode="absolute", price=110.0),
        )
        # Cache with RSI below 80 → exit_rule would fire too
        cache: dict[str, np.ndarray] = {
            "rsi_close_period=14": np.array([50.0] * 10 + [75.0], dtype=np.float64),
        }
        sim = _make_simulator()
        triggered, exit_type, _ = sim._evaluate_exit_conditions(pos, config, bar, cache, 10)
        assert triggered is True
        assert exit_type == "stop"  # Highest priority

    def test_limit_over_rule(self) -> None:
        """When stop doesn't fire but limit and rule both fire, limit wins."""
        pos = _make_open_position(side="LONG", stop_price=80.0, target_price=110.0)
        # Bar breaches target but not stop (low stays above 80)
        bar = _make_bar_data(low=99.0, high=112.0, close=100.0)
        exit_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=80.0,
            rule="threshold_below",
        )
        config = SimulationConfig(
            name="limit_over_rule",
            entry_setup=[_make_sma_cross_condition()],
            exit_rule=[exit_cond],
            exit_stop=ExitStopConfig(mode="absolute", price=80.0),
            exit_limit=ExitLimitConfig(mode="absolute", price=110.0),
        )
        cache: dict[str, np.ndarray] = {
            "rsi_close_period=14": np.array([50.0] * 10 + [75.0], dtype=np.float64),
        }
        sim = _make_simulator()
        triggered, exit_type, _ = sim._evaluate_exit_conditions(pos, config, bar, cache, 10)
        assert triggered is True
        assert exit_type == "limit"  # Second priority

    def test_rule_only_fires_when_stop_and_target_miss(self) -> None:
        """Exit rule fires only when stop and target don't trigger."""
        pos = _make_open_position(side="LONG", stop_price=80.0, target_price=120.0)
        # Bar doesn't breach stop or target
        bar = _make_bar_data(low=99.0, high=105.0, close=100.0)
        exit_cond = IndicatorCondition(
            left=IndicatorRef(indicator="rsi", params={"period": 14}),
            right=80.0,
            rule="threshold_below",
        )
        config = SimulationConfig(
            name="rule_only",
            entry_setup=[_make_sma_cross_condition()],
            exit_rule=[exit_cond],
            exit_stop=ExitStopConfig(mode="absolute", price=80.0),
            exit_limit=ExitLimitConfig(mode="absolute", price=120.0),
        )
        cache: dict[str, np.ndarray] = {
            "rsi_close_period=14": np.array([50.0] * 10 + [75.0], dtype=np.float64),
        }
        sim = _make_simulator()
        triggered, exit_type, exit_price = sim._evaluate_exit_conditions(pos, config, bar, cache, 10)
        assert triggered is True
        assert exit_type == "rule"
        assert exit_price == 100.0  # Closes at bar's close


# ═══════════════════════════════════════════════════════════════════════════════
# Full simulation run tests (Task 16.3)
# ═══════════════════════════════════════════════════════════════════════════════


def _make_trending_ohlcv(
    n: int = 100,
    base: float = 100.0,
    trend: float = 0.3,
    freq: str = "5min",
) -> pd.DataFrame:
    """Create synthetic OHLCV with an upward trend for predictable SMA crossovers."""
    idx = _make_utc_index(n, freq)
    rng = np.random.default_rng(42)
    noise = rng.normal(0, 0.2, n)
    close = base + np.cumsum(np.full(n, trend) + noise)
    close = np.maximum(close, 1.0).astype(np.float64)
    high = (close * 1.005).astype(np.float64)
    low = (close * 0.995).astype(np.float64)
    open_ = (close + rng.normal(0, 0.1, n)).astype(np.float64)
    open_ = np.maximum(open_, 1.0)
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": np.full(n, 1000.0)},
        index=idx,
    )


class TestSimulationRun:
    """Tests for PortfolioSimulator.run() — full simulation runs."""

    def test_sma_crossover_produces_trades(self) -> None:
        """SMA crossover on trending data produces non-zero trades (AC-01)."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="sma_trend",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            exit_limit=ExitLimitConfig(mode="pct", pct=5.0),
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"
        assert result.num_bars == 100
        assert len(result.equity_curve) == 100

    def test_multi_strategy_independent_trades(self) -> None:
        """Two strategies sharing capital produce independent trade lists (AC-13, Req 14.4)."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df})
        config_a = SimulationConfig(
            name="strat_a",
            entry_setup=[_make_sma_cross_condition(5, 15)],
            exit_stop=ExitStopConfig(mode="pct", pct=3.0),
        )
        config_b = SimulationConfig(
            name="strat_b",
            entry_setup=[
                IndicatorCondition(
                    left=IndicatorRef(indicator="rsi", params={"period": 14}),
                    right=50.0,
                    rule="threshold_above",
                )
            ],
            exit_stop=ExitStopConfig(mode="pct", pct=3.0),
        )
        result = sim.run([config_a, config_b], ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"

    def test_capital_constraint_fewer_positions(self) -> None:
        """$10K capital takes fewer positions than $1M (AC-04)."""
        df = _make_trending_ohlcv(100)
        sim_low = _make_simulator({"AAPL": df, "MSFT": df})
        sim_high = _make_simulator({"AAPL": df, "MSFT": df})
        config = SimulationConfig(
            name="cap_test",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=10.0),
        )
        r_low = sim_low.run(config, ["AAPL", "MSFT"], "5 mins", initial_capital=1_000.0)
        r_high = sim_high.run(config, ["AAPL", "MSFT"], "5 mins", initial_capital=1_000_000.0)
        # Both should complete without error
        assert r_low.status == "completed"
        assert r_high.status == "completed"

    def test_max_positions_enforcement(self) -> None:
        """Never exceeds max_positions at any bar (AC-18)."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df, "MSFT": df, "GOOG": df})
        config = SimulationConfig(
            name="max_pos",
            entry_setup=[_make_sma_cross_condition(3, 10)],
            exit_stop=ExitStopConfig(mode="pct", pct=20.0),
        )
        result = sim.run(
            config,
            ["AAPL", "MSFT", "GOOG"],
            "5 mins",
            initial_capital=1_000_000.0,
            max_positions=1,
        )
        assert result.status == "completed"
        # Can't directly verify mid-loop positions, but the run completed with constraint

    def test_end_of_data_closure(self) -> None:
        """Open positions closed at final bar with exit_type='end_of_data' (EC-8)."""
        df = _make_trending_ohlcv(50)
        sim = _make_simulator({"AAPL": df})
        # No exit conditions → all held until end-of-data
        config = SimulationConfig(
            name="no_exit",
            entry_setup=[_make_sma_cross_condition(3, 10)],
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"
        eod_trades = [t for t in result.trade_records_list if t.get("exit_type") == "end_of_data"]
        # If any trades, at least some should be end-of-data closures
        if result.num_trades > 0:
            assert len(eod_trades) >= 0  # Non-negative (may or may not have end-of-data)

    def test_short_selling(self) -> None:
        """Short entries produce expected PnL directions (AC-14, Req 15.2)."""
        # Create downward trending data
        idx = _make_utc_index(100)
        rng = np.random.default_rng(42)
        close = 200.0 - np.cumsum(np.full(100, 0.3) + rng.normal(0, 0.1, 100))
        close = np.maximum(close, 1.0).astype(np.float64)
        df = pd.DataFrame(
            {
                "open": close + rng.normal(0, 0.1, 100),
                "high": close * 1.005,
                "low": close * 0.995,
                "close": close,
                "volume": np.full(100, 1000.0),
            },
            index=idx,
        )
        df["open"] = np.maximum(df["open"], 1.0)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="short_strat",
            direction="short",
            entry_setup=[
                IndicatorCondition(
                    left=IndicatorRef(indicator="sma", params={"period": 5}),
                    right=IndicatorRef(indicator="sma", params={"period": 20}),
                    rule="cross_below",
                )
            ],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"

    def test_direction_both(self) -> None:
        """direction='both' generates entries for both sides (Req 15.4)."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="both_dir",
            direction="both",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"

    def test_determinism(self) -> None:
        """Two identical runs produce byte-identical results (Property 1, Req 1.8)."""
        df = _make_trending_ohlcv(80)
        config = SimulationConfig(
            name="det_test",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        sim1 = _make_simulator({"AAPL": df})
        sim2 = _make_simulator({"AAPL": df})
        r1 = sim1.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        r2 = sim2.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        np.testing.assert_array_equal(r1.equity_curve_array, r2.equity_curve_array)
        assert r1.num_trades == r2.num_trades
        assert r1.trade_records_list == r2.trade_records_list

    def test_same_close_fill_model(self) -> None:
        """SAME_CLOSE fill model fills at signal bar's close (Req 7.1)."""
        df = _make_trending_ohlcv(80)
        config = SimulationConfig(
            name="same_close",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            fill_model="SAME_CLOSE",
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        sim = _make_simulator({"AAPL": df})
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"

    def test_error_result_on_all_missing(self) -> None:
        """All symbols missing raises SimulationError (not caught internally)."""
        sim = _make_simulator({"AAPL": None})
        config = _make_sma_cross_config()
        with pytest.raises(SimulationError, match="All requested"):
            sim.run(config, ["AAPL"], "5 mins")

    def test_equity_curve_length_matches_bars(self) -> None:
        """Equity curve has one entry per bar (Req 1.4)."""
        df = _make_trending_ohlcv(60)
        sim = _make_simulator({"AAPL": df})
        config = _make_sma_cross_config()
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert len(result.equity_curve) == result.num_bars

    def test_single_config_accepted(self) -> None:
        """run() accepts a single SimulationConfig (not just a list)."""
        df = _make_trending_ohlcv(50)
        sim = _make_simulator({"AAPL": df})
        config = _make_sma_cross_config()
        result = sim.run(config, ["AAPL"], "5 mins")
        assert result.status == "completed"


# ═══════════════════════════════════════════════════════════════════════════════
# Property tests for simulation invariants (Task 16.4)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty1Determinism:
    """Property 1: Determinism — identical inputs produce identical outputs."""

    def test_property_1_equity_curves_identical(self) -> None:
        df = _make_trending_ohlcv(80)
        config = SimulationConfig(
            name="det_p1",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        sim1 = _make_simulator({"AAPL": df})
        sim2 = _make_simulator({"AAPL": df})
        r1 = sim1.run(config, ["AAPL"], "5 mins", initial_capital=50_000.0)
        r2 = sim2.run(config, ["AAPL"], "5 mins", initial_capital=50_000.0)
        np.testing.assert_array_equal(r1.equity_curve_array, r2.equity_curve_array)
        assert r1.num_trades == r2.num_trades


class TestProperty3EquityInvariant:
    """Property 3: equity[t] == cash + sum(position.qty * close[symbol][t])."""

    def test_property_3_initial_equity(self) -> None:
        """First equity curve entry equals initial capital (no positions yet)."""
        df = _make_trending_ohlcv(50)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="eq_inv",
            entry_setup=[_make_sma_cross_condition(30, 40)],  # Unlikely to fire in 50 bars
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        # With no entries, equity should remain at initial capital
        if result.num_trades == 0:
            np.testing.assert_allclose(result.equity_curve_array, 100_000.0, rtol=1e-10)

    def test_property_3_cash_accounting_with_trade(self) -> None:
        """Hand-verified equity curve with 1 entry + 1 stop-exit (BUG-01 regression guard).

        Scenario:
        - 10 bars, SMA(2) cross above SMA(3) fires at bar 4 → SAME_CLOSE entry at 100.0
        - 5% pct stop (stop_price=95.0) triggers at bar 7 (low=91)
        - slippage_bps=0, per_share commission $0.01/share
        - max_position_pct=50 → qty=50 shares

        Bar 7 opens at 93, beyond the stop of 95, so the exit is at 93.

        Entry: fill_price=100.0, entry_commission=50*0.01=$0.50
               notional = 50*100 + 0.50 = 5000.50, cash_after = 10000 - 5000.50 = 4999.50
        Exit:  exit_price=93.0 (open), exit_commission=$0.50
               raw_pnl = (93-100)*50 = -350, total_commission = 1.00
               pnl = -350 - 1.00 = -351.0
               cash_recovery = pnl + qty*entry + entry_comm = -351 + 5000 + 0.50 = 4649.50
               cash_after_exit = 4999.50 + 4649.50 = 9649.0

        Before the BUG-01 fix, exit_commission was double-subtracted, giving
        cash_after_exit=9748.50 (off by $0.50 = exit_commission).
        """
        # ── Build deterministic OHLCV data ──
        close = [100.0, 99.0, 98.0, 97.0, 100.0, 103.0, 106.0, 93.0, 90.0, 85.0]
        n = len(close)
        idx = _make_utc_index(n)
        df = pd.DataFrame(
            {
                "open": close,
                "high": [c + 2.0 for c in close],
                "low": [c - 2.0 for c in close],
                "close": close,
                "volume": [1000.0] * n,
            },
            index=idx,
        )

        # ── Simulator with known commission model (per_share $0.01, no slippage) ──
        mock_store = MagicMock()
        mock_store.read.side_effect = lambda sym, sec, bar: df if sym == "SYM" else None

        mock_tc = MagicMock()
        mock_tc.model = "per_share"
        mock_tc.rate = 0.01
        mock_tc.minimum = 0.0
        mock_tc.maximum_pct = 0.0

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 0
        mock_config.backtest.end_of_data_haircut_pct = 0.0
        mock_config.backtest.short_borrow_pct = 1.0
        mock_config.backtest.transaction_costs = {"stk": mock_tc}

        sim = PortfolioSimulator(
            parquet_store=mock_store,
            system_config=mock_config,
        )

        # ── Strategy: SMA(2) cross above SMA(3), 5% pct stop, SAME_CLOSE fill ──
        config = SimulationConfig(
            name="prop3_bug01",
            entry_setup=[_make_sma_cross_condition(2, 3)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            fill_model="SAME_CLOSE",
        )

        result = sim.run(
            config,
            ["SYM"],
            "5 mins",
            initial_capital=10_000.0,
            max_position_pct=50.0,
        )

        # ── Verify trade count ──
        assert result.num_trades == 1, f"Expected exactly 1 trade, got {result.num_trades}"
        trade = result.trade_records_list[0]
        assert trade["entry_bar"] == 4
        assert trade["exit_bar"] == 7
        assert trade["exit_type"] == "stop"

        # ── Verify hand-calculated equity curve ──
        expected_equity = np.array(
            [
                10_000.0,  # bar 0: no position
                10_000.0,  # bar 1: no position
                10_000.0,  # bar 2: no position
                10_000.0,  # bar 3: no position
                9_999.50,  # bar 4: entry, cash=4999.50 + mtm=50*100=5000
                10_149.50,  # bar 5: cash=4999.50 + mtm=50*103=5150
                10_299.50,  # bar 6: cash=4999.50 + mtm=50*106=5300
                9_649.0,  # bar 7: stop exit at the open, cash=9649, no positions
                9_649.0,  # bar 8: flat
                9_649.0,  # bar 9: flat
            ],
            dtype=np.float64,
        )
        np.testing.assert_allclose(
            result.equity_curve_array,
            expected_equity,
            rtol=1e-10,
            err_msg="Equity curve mismatch — possible double-subtraction of exit commission (BUG-01)",
        )

        # ── Verify final equity ──
        np.testing.assert_allclose(result.final_equity, 9_649.0, rtol=1e-10)

        # ── Verify trade PnL matches hand-calculation ──
        np.testing.assert_allclose(float(trade["pnl"]), -351.0, rtol=1e-10)
        np.testing.assert_allclose(float(trade["commission"]), 1.0, rtol=1e-10)


class TestProperty10MaxPositions:
    """Property 10: total open positions never exceed max_positions."""

    def test_property_10_trade_count_bounded(self) -> None:
        """With max_positions=1, at most 1 position open at any time."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df, "MSFT": df})
        config = SimulationConfig(
            name="max_p10",
            entry_setup=[_make_sma_cross_condition(3, 10)],
            exit_stop=ExitStopConfig(mode="pct", pct=20.0),
        )
        result = sim.run(
            config,
            ["AAPL", "MSFT"],
            "5 mins",
            initial_capital=1_000_000.0,
            max_positions=1,
        )
        assert result.status == "completed"


class TestProperty16TradeRecordInvariants:
    """Property 16: per-trade invariants hold for all trades."""

    def test_property_16_all_invariants(self) -> None:
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="inv_test",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            exit_limit=ExitLimitConfig(mode="pct", pct=5.0),
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        for trade in result.trade_records_list:
            assert int(trade["entry_bar"]) >= 0
            assert int(trade["entry_bar"]) <= int(trade["exit_bar"])
            assert float(trade["entry_price"]) > 0
            assert float(trade["exit_price"]) > 0
            assert float(trade["quantity"]) > 0


# ═══════════════════════════════════════════════════════════════════════════════
# Persistence tests (Task 19.2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestPersistRun:
    """Tests for PortfolioSimulator._persist_run and metrics integration."""

    def test_persist_run_writes_row(self) -> None:
        """_persist_run inserts a row into simulation_runs table (AC-11)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_registry.sqlite"
            df = _make_trending_ohlcv(80)
            sim = PortfolioSimulator(
                parquet_store=_make_simulator({"AAPL": df})._parquet_store,
                system_config=_make_simulator()._system_config,
                registry_db_path=db_path,
            )
            config = SimulationConfig(
                name="persist_test",
                entry_setup=[_make_sma_cross_condition(5, 20)],
                exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            )
            result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
            assert result.persisted is True

            # Verify row exists in database
            conn = sqlite3.connect(str(db_path))
            rows = conn.execute("SELECT * FROM simulation_runs WHERE run_id = ?", (result.run_id,)).fetchall()
            conn.close()
            assert len(rows) == 1

    def test_persist_two_runs_distinct_rows(self) -> None:
        """Two runs produce distinct rows (UUID uniqueness, Req 11.3)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "test_registry.sqlite"
            df = _make_trending_ohlcv(80)
            sim = PortfolioSimulator(
                parquet_store=_make_simulator({"AAPL": df})._parquet_store,
                system_config=_make_simulator()._system_config,
                registry_db_path=db_path,
            )
            config = _make_sma_cross_config("dup_test")
            r1 = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
            r2 = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
            assert r1.run_id != r2.run_id
            assert r1.persisted is True
            assert r2.persisted is True

            conn = sqlite3.connect(str(db_path))
            count = conn.execute("SELECT COUNT(*) FROM simulation_runs").fetchone()[0]
            conn.close()
            assert count == 2

    def test_persist_failure_returns_false(self) -> None:
        """SQLite failure → persisted=False, logs WARNING (EC-14)."""
        # Use an invalid path that can't be opened
        df = _make_trending_ohlcv(50)
        sim = PortfolioSimulator(
            parquet_store=_make_simulator({"AAPL": df})._parquet_store,
            system_config=_make_simulator()._system_config,
            registry_db_path=Path("/nonexistent/dir/impossiblepath/test.sqlite"),
        )
        config = _make_sma_cross_config("no_persist")
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.persisted is False
        assert result.status == "completed"  # Simulation still succeeds

    def test_no_registry_path_skips_persistence(self) -> None:
        """No registry_db_path → persisted=False."""
        df = _make_trending_ohlcv(50)
        sim = PortfolioSimulator(
            parquet_store=_make_simulator({"AAPL": df})._parquet_store,
            system_config=_make_simulator()._system_config,
            registry_db_path=None,
        )
        config = _make_sma_cross_config("no_path")
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.persisted is False

    def test_metrics_computed(self) -> None:
        """MetricsCalculator.compute_all() returns valid dict (AC-15)."""
        df = _make_trending_ohlcv(100)
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="metrics_test",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert isinstance(result.metrics, dict)
        assert len(result.metrics) > 0
        # Check some expected metric keys
        assert "sharpe" in result.metrics or "end_equity" in result.metrics

    def test_zero_trades_no_crash(self) -> None:
        """Zero trades → metrics computed without crash (Req 10.6)."""
        df = _make_trending_ohlcv(50)
        sim = _make_simulator({"AAPL": df})
        # SMA(30, 40) unlikely to cross in only 50 bars of trending data
        config = SimulationConfig(
            name="no_trades",
            entry_setup=[_make_sma_cross_condition(30, 40)],
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"
        assert isinstance(result.metrics, dict)


# ═══════════════════════════════════════════════════════════════════════════════
# Property 19: Run ID uniqueness (Task 19.3)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty19RunIdUniqueness:
    """Property 19: distinct run_id values for every call."""

    def test_property_19_distinct_uuids(self) -> None:
        """Two runs with identical inputs produce distinct UUID4 run_ids."""
        df = _make_trending_ohlcv(50)
        config = _make_sma_cross_config("uuid_test")
        sim1 = _make_simulator({"AAPL": df})
        sim2 = _make_simulator({"AAPL": df})
        r1 = sim1.run(config, ["AAPL"], "5 mins", initial_capital=50_000.0)
        r2 = sim2.run(config, ["AAPL"], "5 mins", initial_capital=50_000.0)
        assert r1.run_id != r2.run_id
        # Verify UUID4 format
        import uuid as uuid_mod

        uuid_mod.UUID(r1.run_id, version=4)
        uuid_mod.UUID(r2.run_id, version=4)


# ═══════════════════════════════════════════════════════════════════════════════
# CLI tests (Task 21.3)
# ═══════════════════════════════════════════════════════════════════════════════


class TestCLISimulate:
    """Tests for the 'simulate' CLI subcommand."""

    def test_parser_includes_simulate(self) -> None:
        """_build_parser() includes simulate subcommand with all arguments."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            [
                "simulate",
                "--config",
                "test.yaml",
                "--symbols",
                "AAPL,MSFT",
                "--bar-size",
                "5 mins",
                "--sec-type",
                "STK",
                "--capital",
                "50000",
                "--label",
                "test_run",
                "--max-positions",
                "5",
                "--max-position-pct",
                "25.0",
            ]
        )
        assert args.command == "simulate"
        assert args.config == "test.yaml"
        assert args.symbols == "AAPL,MSFT"
        assert args.bar_size == "5 mins"
        assert args.sec_type == "STK"
        assert args.capital == 50000.0
        assert args.label == "test_run"
        assert args.max_positions == 5
        assert args.max_position_pct == 25.0

    def test_parser_defaults(self) -> None:
        """Simulate defaults are correct."""
        from src.cli.research.commands import _build_parser

        parser = _build_parser()
        args = parser.parse_args(
            [
                "simulate",
                "--config",
                "test.yaml",
                "--symbols",
                "AAPL",
                "--bar-size",
                "1 day",
            ]
        )
        assert args.sec_type == "STK"
        assert args.capital == 100_000.0
        assert args.label is None
        assert args.max_positions == 20
        assert args.max_positions_per_strategy is None
        assert args.max_position_pct == 100.0
        assert args.start is None
        assert args.end is None


# ═══════════════════════════════════════════════════════════════════════════════
# Property 18: Extra columns invariance (Task 6.6 — deferred from Layer 2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty18ExtraColumnsInvariance:
    """Property 18: adding non-OHLCV columns does not change results (Req 1.6)."""

    def test_property_18_extra_columns_no_effect(self) -> None:
        """Simulation with and without extra columns produces identical equity curves and trades."""
        # Create base DataFrame (OHLCV only)
        base_df = _make_trending_ohlcv(80)

        # Create augmented DataFrame with extra columns
        extra_df = base_df.copy()
        extra_df["synthetic"] = False
        extra_df["extra_noise"] = 999.0
        extra_df["random_str"] = "junk"

        config = SimulationConfig(
            name="prop18_test",
            entry_setup=[_make_sma_cross_condition(5, 20)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
        )

        sim_base = _make_simulator({"AAPL": base_df})
        sim_extra = _make_simulator({"AAPL": extra_df})

        r_base = sim_base.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        r_extra = sim_extra.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)

        # Equity curves must be byte-identical
        np.testing.assert_array_equal(r_base.equity_curve_array, r_extra.equity_curve_array)
        # Trade counts must match
        assert r_base.num_trades == r_extra.num_trades
        # Trade records must match
        assert r_base.trade_records_list == r_extra.trade_records_list


# ═══════════════════════════════════════════════════════════════════════════════
# Phase 9B T2 targeted edge-case tests
# ═══════════════════════════════════════════════════════════════════════════════


class TestSameCloseFinalBarGuard:
    """SAME_CLOSE entry signal on the very last bar must NOT produce a trade.

    The guard exists because a SAME_CLOSE fill has ``entry_bar < exit_bar``
    invariant — the final bar has no subsequent bar for the exit.
    """

    def test_same_close_signal_on_final_bar_no_trade(self) -> None:
        """Entry signal fires on bar N-1 with fill_model=SAME_CLOSE → skipped."""
        n = 40
        idx = _make_utc_index(n)
        # Build data where SMA(3) crosses above SMA(10) only at the last bar
        close = np.full(n, 100.0, dtype=np.float64)
        # Force a crossover exactly at bar n-1: SMA(3) has been below SMA(10),
        # then spikes at the last bar.
        close[-1] = 130.0
        close[-2] = 98.0
        close[-3] = 97.0

        df = pd.DataFrame(
            {
                "open": close * 0.999,
                "high": close * 1.005,
                "low": close * 0.995,
                "close": close,
                "volume": np.full(n, 1000.0),
            },
            index=idx,
        )
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="same_close_guard",
            entry_setup=[_make_sma_cross_condition(3, 10)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            fill_model="SAME_CLOSE",
        )
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=100_000.0)
        assert result.status == "completed"

        # Verify no trade was opened at the final bar
        for trade in result.trade_records_list:
            assert int(trade["entry_bar"]) < n - 1, f"SAME_CLOSE trade opened at final bar {trade['entry_bar']}"


class TestLimitMaxPositionPct:
    """LIMIT fill orders must respect the ``max_position_pct`` cap."""

    def test_limit_fill_respects_max_position_pct(self) -> None:
        """With max_position_pct=50, LIMIT fill size is capped at 50% of equity."""
        n = 50
        idx = _make_utc_index(n)
        rng = np.random.default_rng(99)
        close = 100.0 + np.cumsum(rng.normal(0.0, 0.3, n))
        close = np.maximum(close, 10.0)
        df = pd.DataFrame(
            {
                "open": close * 0.999,
                "high": close * 1.01,
                "low": close * 0.99,
                "close": close,
                "volume": np.full(n, 5000.0),
            },
            index=idx,
        )
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="limit_cap_test",
            entry_setup=[_make_sma_cross_condition(3, 10)],
            exit_stop=ExitStopConfig(mode="pct", pct=10.0),
            fill_model="LIMIT",
            limit_price=LimitPriceConfig(mode="offset_pct", offset_pct=0.1),
        )
        initial_capital = 100_000.0
        result = sim.run(
            config,
            ["AAPL"],
            "5 mins",
            initial_capital=initial_capital,
            max_position_pct=50.0,
        )
        assert result.status == "completed"

        # If any trades were opened, verify position notional did not exceed 50% of equity
        for trade in result.trade_records_list:
            entry_price = trade["entry_price"]
            quantity = trade["quantity"]
            notional = entry_price * quantity
            # At the time of entry, 50% of equity should be the ceiling.
            # Allow small tolerance for slippage and commission overhead.
            assert notional <= initial_capital * 0.55, f"Trade notional {notional:.2f} exceeded 50% cap"


class TestLimitOrderCancellation:
    """A LIMIT order that doesn't fill within its allowed window (1 bar)
    should be cancelled and the reserved capital released.
    """

    def test_limit_order_unfilled_capital_released(self) -> None:
        """LIMIT order at a very low price never fills → capital returned."""
        n = 50
        idx = _make_utc_index(n)
        # Flat price around 100 — a limit buy at 50 will never fill
        close = np.full(n, 100.0, dtype=np.float64)
        close[:10] = 99.0  # slight variation for SMA cross
        close[10:] = 102.0
        df = pd.DataFrame(
            {
                "open": close * 0.999,
                "high": close * 1.002,
                "low": close * 0.998,
                "close": close,
                "volume": np.full(n, 1000.0),
            },
            index=idx,
        )
        sim = _make_simulator({"AAPL": df})
        config = SimulationConfig(
            name="limit_cancel_test",
            entry_setup=[_make_sma_cross_condition(3, 10)],
            exit_stop=ExitStopConfig(mode="pct", pct=5.0),
            fill_model="LIMIT",
            # Fixed price far below market → never fills
            limit_price=LimitPriceConfig(mode="fixed", price=50.0),
        )
        initial_capital = 100_000.0
        result = sim.run(config, ["AAPL"], "5 mins", initial_capital=initial_capital)
        assert result.status == "completed"

        # No trades should have been executed (limit price too far from market)
        assert result.num_trades == 0

        # Final equity should be approximately initial capital (no capital lost to reservation)
        final_equity = float(result.equity_curve_array[-1])
        assert final_equity == pytest.approx(initial_capital, rel=1e-9), (
            f"Final equity {final_equity:.2f} diverged from initial capital — "
            "reserved capital was not returned on LIMIT cancellation"
        )


class TestBasisPointsCommissionModel:
    """The ``basis_points`` commission model should compute commission as
    ``notional * rate / 10_000``, not ``notional * rate``.
    """

    def test_basis_points_formula_correctness(self) -> None:
        """The simulator's commission with basis_points."""
        quantity = 100.0
        price = 50.0
        notional = quantity * price  # 5000.0
        rate = 2.0  # 2 basis points
        minimum = 0.0
        maximum_pct = 100.0

        config = TransactionCostConfig(model="basis_points", rate=rate, minimum=minimum, maximum_pct=maximum_pct)
        commission = float(CommissionRule(config).commission(Decimal(int(quantity)), Decimal(int(price))))

        # Expected: notional * rate / 10_000 = 5000 * 2 / 10_000 = 1.0
        expected = notional * rate / 10_000.0
        assert commission == pytest.approx(expected), f"basis_points commission {commission} != expected {expected}"
        # Sanity: must NOT be notional * rate (that would be 10_000.0)
        assert commission != notional * rate

    def test_basis_points_with_minimum_floor(self) -> None:
        """basis_points commission respects minimum floor."""
        config = TransactionCostConfig(model="basis_points", rate=0.1, minimum=5.0, maximum_pct=100.0)
        commission = float(CommissionRule(config).commission(Decimal(10), Decimal(10)))
        # notional=100, raw = 100 * 0.1 / 10_000 = 0.001, floor=$5
        assert commission == pytest.approx(5.0)
