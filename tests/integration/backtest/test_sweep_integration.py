"""End-to-end integration test for the Vectorbt Screener pipeline.

Exercises the FULL pipeline with realistic mock data matching exact IBKR shape:
  - Real ParquetStore (write + read against tmp directory)
  - Real SweepEngine orchestration
  - Real VectorbtAdapter with NumPy fallback simulation
  - Real MetricsCalculator and RankingEngine
  - Real JSON output validation via SweepOutput Pydantic model

No TWS connection required — fully offline using synthetic price data
written to a real ParquetStore instance in a temporary directory.

Requirement Trace: Req 2.1, 4.2, 9.3, 9.4
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
import pytest
import yaml

from src.backtest.parameter_sweep import (
    CrossAbove,
    CrossBelow,
    IndicatorDef,
    ParameterSpace,
    ParamRange,
    SweepConfig,
    TimeInBars,
    load_sweep_config,
)
from src.backtest.vectorbt_screener import (
    SweepEngine,
    SweepOutput,
)
from src.core.config import SystemConfig
from src.core.errors import SweepConfigurationError, SweepExecutionError
from src.data.historical.parquet_store import ParquetStore
from src.strategy.base import BaseStrategy


if TYPE_CHECKING:
    from pathlib import Path


# ---------------------------------------------------------------------------
# Markers
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Test Strategy — realistic SMA crossover with ParameterSpace
# ---------------------------------------------------------------------------


class SMACrossoverStrategy(BaseStrategy):
    """Minimal deterministic strategy for integration testing.

    Uses SMA crossover (fast crosses above slow for entry, fast crosses
    below slow for exit). Parameter space varies fast_period and slow_period.
    """

    name = "sma_crossover_integration"

    @property
    def timeframe(self) -> str:
        return "5 mins"

    @property
    def min_warmup_bars(self) -> int:
        return 30

    def generate_signals(self, data: pd.DataFrame) -> dict:
        return {
            "signal": 0,
            "confidence": 0.0,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 99.0, "take_profit_price": 101.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return None


# Attach parameter space as a class attribute (required by SweepEngine)
SMACrossoverStrategy.parameter_space = ParameterSpace(
    parameters={
        "fast_period": ParamRange(start=5, stop=15, step=5),
        "slow_period": ParamRange(start=20, stop=30, step=5),
    },
    indicators=[
        IndicatorDef(func="sma", input_col="close", param_key="fast_period", output_name="sma_fast"),
        IndicatorDef(func="sma", input_col="close", param_key="slow_period", output_name="sma_slow"),
    ],
    entry_rule=CrossAbove(indicator_a="sma_fast", indicator_b="sma_slow"),
    exit_rule=CrossBelow(indicator_a="sma_fast", indicator_b="sma_slow"),
)


class TimeExitStrategy(BaseStrategy):
    """Strategy using TimeInBars exit for integration coverage."""

    name = "time_exit_integration"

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
            "metadata": {"stop_loss_price": 99.0, "take_profit_price": 101.0},
        }

    def on_fill(self, fill_event: dict) -> None:
        return None


TimeExitStrategy.parameter_space = ParameterSpace(
    parameters={
        "fast_period": ParamRange(start=5, stop=10, step=5),
        "hold_bars": ParamRange(start=5, stop=10, step=5),
    },
    indicators=[
        IndicatorDef(func="sma", input_col="close", param_key="fast_period", output_name="sma_fast"),
        IndicatorDef(func="ema", input_col="close", param_key="fast_period", output_name="ema_fast"),
    ],
    entry_rule=CrossAbove(indicator_a="sma_fast", indicator_b="ema_fast"),
    exit_rule=TimeInBars(bar_count_param="hold_bars"),
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _generate_realistic_ohlcv(
    n_bars: int = 500,
    start: str = "2023-01-03 09:30:00",
    seed: int = 42,
) -> pd.DataFrame:
    """Generate realistic OHLCV data matching exact IBKR format.

    Produces a trending-with-mean-reversion price series to ensure
    crossover signals fire during the sweep.
    """
    rng = np.random.default_rng(seed)

    # Generate a price series with trend + mean-reversion
    drift = 0.0002
    vol = 0.005
    returns = drift + vol * rng.standard_normal(n_bars)
    close = 150.0 * np.exp(np.cumsum(returns))

    # Construct realistic OHLCV from close
    noise = rng.uniform(0.001, 0.003, n_bars)
    high = close * (1 + noise)
    low = close * (1 - noise)
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    volume = rng.uniform(10000, 100000, n_bars).astype(np.float64)

    index = pd.date_range(start=start, periods=n_bars, freq="5min", tz="UTC")

    return pd.DataFrame(
        {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "volume": volume,
        },
        index=index,
    )


@pytest.fixture
def parquet_store(tmp_path: Path) -> ParquetStore:
    """Create a real ParquetStore backed by a temp directory."""
    storage_root = tmp_path / "historical"
    storage_root.mkdir()
    return ParquetStore(storage_root)


@pytest.fixture
def system_config(tmp_path: Path) -> SystemConfig:
    """Create a valid SystemConfig with temp directory paths."""
    config_data = {
        "ibkr": {
            "host": "127.0.0.1",
            "port": 7497,
            "client_id_live": 1,
            "client_id_paper": 2,
            "heartbeat_timeout_sec": 10,
            "outbound_msg_rate_limit": 50,
            "trading_mode": "paper",
        },
        "storage": {
            "historical_data_path": str(tmp_path / "historical"),
            "strategy_registry_db": str(tmp_path / "registry.sqlite"),
            "live_state_db": str(tmp_path / "live_state.sqlite"),
            "audit_db": str(tmp_path / "audit.sqlite"),
            "log_dir": str(tmp_path / "logs"),
        },
        "risk": {
            "kill_switch_max_drawdown_pct": 5.0,
            "drawdown_reference": "high_water_mark",
            "daily_drawdown_reference": "session_start",
            "max_position_size_usd": 50000,
            "daily_loss_limit_usd": 10000,
            "per_strategy_max_notional_usd": 25000,
            "per_strategy_max_contracts": 100,
            "concentration_limit_pct": 30.0,
            "margin_excess_liquidity_floor_usd": 5000,
            "gap_scenario_action": "flatten_and_halt",
            "reconciliation_policy": "halt_and_alert",
        },
        "capital": {
            "allocation_model": "weighted",
            "strategy_weights": {},
            "reservation_mode": "hard",
        },
        "backtest": {
            "default_slippage_bps": 2,
            "transaction_cost_model": "tiered",
            "oos_split_ratio": 0.3,
            "data_split_method": "temporal",
            "transaction_costs": {
                "equities": {"model": "per_share", "rate": 0.005, "minimum": 1.0, "maximum_pct": 0.5},
            },
        },
        "llm": {
            "provider": "generic",
            "model": "",
            "api_key_env_var": "LLM_API_KEY",
            "max_refinement_iterations": 3,
        },
        "strategy": {
            "computation_time_budget_ms": 100,
            "budget_violation_warn_threshold": 1,
            "budget_violation_disable_threshold": 3,
        },
        "drift": {
            "rolling_window_days": 30,
            "evaluation_frequency": "end_of_session",
            "sigma_warn": 1.5,
            "sigma_pause": 2.0,
            "sigma_flatten": 3.0,
        },
        "logging": {
            "level": "INFO",
            "retention_days": 90,
            "rotate_max_mb": 50,
        },
        "notifications": {
            "telegram_bot_token_env_var": "TELEGRAM_BOT_TOKEN",
            "telegram_chat_id": "",
            "critical_events": [],
        },
        "shutdown": {
            "mode": "full",
            "leave_orders_on_exchange": True,
        },
        "execution": {
            "lifecycle_policy": "market_close",
            "time_bound_default_seconds": 30,
        },
        "data": {
            "base_bar_interval": "5 mins",
            "aggregation_targets": [],
        },
    }
    return SystemConfig.model_validate(config_data)


@pytest.fixture
def sweep_config(tmp_path: Path) -> SweepConfig:
    """Create a SweepConfig from a real YAML file in tmp directory."""
    config_data = {
        "weights": {
            "sharpe": 0.30,
            "sortino": 0.20,
            "max_drawdown": 0.20,
            "calmar": 0.10,
            "win_rate": 0.10,
            "profit_factor": 0.10,
        },
        "polarity": {
            "sharpe": "positive",
            "sortino": "positive",
            "max_drawdown": "negative",
            "calmar": "positive",
            "win_rate": "positive",
            "profit_factor": "positive",
        },
        "selection": {
            "top_n": 3,
            "max_grid_size": 100000,
            "max_memory_mb": 4096,
        },
        "pruning": {
            "min_trades": 2,
            "min_sharpe": -10.0,
        },
    }
    config_path = tmp_path / "sweep_config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")
    return load_sweep_config(config_path)


@pytest.fixture
def populated_store(parquet_store: ParquetStore) -> tuple[ParquetStore, list[str]]:
    """Write realistic OHLCV data for 3 symbols into the ParquetStore."""
    symbols = ["AAPL", "MSFT", "GOOG"]
    for i, symbol in enumerate(symbols):
        df = _generate_realistic_ohlcv(n_bars=500, seed=42 + i)
        parquet_store.write(df, symbol=symbol, sec_type="STK", bar_size="5 mins")
    return parquet_store, symbols


# ---------------------------------------------------------------------------
# Integration Tests
# ---------------------------------------------------------------------------


class TestFullPipelineEndToEnd:
    """Exercises the complete sweep pipeline from Parquet → JSON output."""

    def test_full_sweep_produces_valid_json_output(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Full pipeline: load data → compute → rank → OOS validate → serialize."""
        store, symbols = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        # Change working directory to tmp_path so output goes to tmp
        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=symbols,
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        # Verify all symbols produced output
        assert len(results) == 3
        for symbol in symbols:
            assert symbol in results
            output_path = tmp_path / results[symbol]
            assert output_path.exists()
            assert output_path.suffix == ".json"

    def test_output_json_validates_against_sweep_output_model(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Output JSON must parse cleanly into SweepOutput Pydantic model."""
        store, symbols = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        output_path = tmp_path / results["AAPL"]
        raw_json = json.loads(output_path.read_text(encoding="utf-8"))

        # Must validate without error
        parsed = SweepOutput.model_validate(raw_json)
        assert parsed.metadata.strategy_name == "sma_crossover_integration"
        assert parsed.metadata.symbol == "AAPL"
        assert parsed.metadata.bar_size == "5 mins"
        assert parsed.metadata.sec_type == "STK"
        assert parsed.metadata.oos_split_ratio == 0.3

    def test_source_hash_is_valid_sha256(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Source hash in metadata must be valid SHA-256 hex string."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        output_path = tmp_path / results["AAPL"]
        parsed = SweepOutput.model_validate_json(output_path.read_text(encoding="utf-8"))

        # SHA-256 = 64 hex characters
        assert re.fullmatch(r"[0-9a-f]{64}", parsed.metadata.source_hash) is not None

    def test_total_combinations_matches_grid_cardinality(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Metadata total_combinations must equal parameter space cardinality."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))

        # fast_period: [5, 10, 15] = 3 values, slow_period: [20, 25, 30] = 3 values
        expected_cardinality = 3 * 3
        assert parsed.metadata.total_combinations == expected_cardinality

    def test_results_ranked_by_composite_score_descending(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Output results list must be sorted by composite_score non-increasing."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))

        if len(parsed.results) >= 2:
            scores = [r.composite_score for r in parsed.results]
            for i in range(len(scores) - 1):
                assert scores[i] >= scores[i + 1], (
                    f"Results not sorted descending at index {i}: {scores[i]} < {scores[i + 1]}"
                )

    def test_top_n_capped_by_config(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Number of results capped at sweep_config.selection.top_n."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))
        assert len(parsed.results) <= sweep_config.selection.top_n


class TestMultiSymbolProcessing:
    """Validates multi-symbol execution behaviour."""

    def test_missing_symbol_excluded_without_halting(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """A symbol with no data is skipped; others process normally."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL", "NONEXISTENT", "MSFT"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        # NONEXISTENT has no data — should be excluded
        assert "NONEXISTENT" not in results
        assert "AAPL" in results
        assert "MSFT" in results

    def test_all_symbols_missing_raises_execution_error(
        self,
        parquet_store: ParquetStore,
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """If no data at all, SweepExecutionError raised."""
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=parquet_store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            with pytest.raises(SweepExecutionError, match="No data available"):
                engine.run_sweep(
                    strategy_class=SMACrossoverStrategy,
                    symbols=["FAKE1", "FAKE2"],
                    bar_size="5 mins",
                    sec_type="STK",
                )
        finally:
            os.chdir(original_cwd)


class TestDateRangeFiltering:
    """Validates --start/--end date range filtering."""

    def test_date_range_restricts_data(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Start/end dates filter the data before sweep execution."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        # Full data starts at 2023-01-03 09:30. Restrict to a subset.
        start_date = datetime(2023, 1, 3, 10, 0, tzinfo=UTC)
        end_date = datetime(2023, 1, 3, 14, 0, tzinfo=UTC)

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
                start_date=start_date,
                end_date=end_date,
            )
        finally:
            os.chdir(original_cwd)

        # Should still produce output (subset of data)
        assert "AAPL" in results
        assert (tmp_path / results["AAPL"]).exists()


class TestTimeInBarsExitRule:
    """Integration coverage for TimeInBars exit rule strategy."""

    def test_time_exit_strategy_produces_output(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """TimeInBars exit rule strategy produces valid sweep output."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=TimeExitStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        assert "AAPL" in results
        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))
        assert parsed.metadata.strategy_name == "time_exit_integration"


class TestMetricValues:
    """Validates that computed metrics are plausible."""

    def test_metrics_profiles_contain_all_six_fields(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Each PerformanceProfile has all 6 metrics in IS and OOS profiles."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))

        metric_fields = set(type(parsed.results[0].is_metrics).model_fields.keys())
        for profile in parsed.results:
            is_fields = set(type(profile.is_metrics).model_fields.keys())
            oos_fields = set(type(profile.oos_metrics).model_fields.keys())
            assert is_fields == metric_fields
            assert oos_fields == metric_fields

    def test_max_drawdown_is_non_positive(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Max drawdown should always be <= 0 (it's a loss measure)."""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        parsed = SweepOutput.model_validate_json((tmp_path / results["AAPL"]).read_text(encoding="utf-8"))

        for profile in parsed.results:
            assert profile.is_metrics.max_drawdown <= 0.0
            assert profile.oos_metrics.max_drawdown <= 0.0


class TestOutputPathConstruction:
    """Validates output file naming and directory structure."""

    def test_path_follows_convention(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """Output path: research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}.json"""
        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=SMACrossoverStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        output_path = results["AAPL"]
        # Path relative to cwd should follow:
        # research/optimized_params/sma_crossover_integration_STK/5 mins/AAPL.json
        parts = output_path.parts
        assert "research" in parts
        assert "optimized_params" in parts
        assert "sma_crossover_integration_STK" in parts
        assert "5 mins" in parts
        assert parts[-1] == "AAPL.json"


class TestDeterminismGate:
    """Verifies determinism verification is enforced at integration level."""

    def test_non_deterministic_strategy_rejected(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """A non-deterministic strategy raises SweepConfigurationError."""
        import random

        class NonDeterministicStrategy(BaseStrategy):
            @property
            def name(self) -> str:
                return "nondeterministic"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 10

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {
                    "signal": random.choice([-1, 0, 1]),  # noqa: S311
                    "confidence": random.random(),  # noqa: S311
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 99.0, "take_profit_price": 101.0},
                }

            def on_fill(self, fill_event: dict) -> None:
                return None

        NonDeterministicStrategy.parameter_space = ParameterSpace(
            parameters={"fast_period": ParamRange(start=5, stop=10, step=5)},
            indicators=[
                IndicatorDef(func="sma", input_col="close", param_key="fast_period", output_name="sma_fast"),
            ],
            entry_rule=CrossAbove(indicator_a="sma_fast", indicator_b="sma_fast"),
            exit_rule=CrossBelow(indicator_a="sma_fast", indicator_b="sma_fast"),
        )

        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            with pytest.raises(SweepConfigurationError, match="determinism"):
                engine.run_sweep(
                    strategy_class=NonDeterministicStrategy,
                    symbols=["AAPL"],
                    bar_size="5 mins",
                    sec_type="STK",
                )
        finally:
            os.chdir(original_cwd)

    def test_missing_parameter_space_rejected(
        self,
        populated_store: tuple[ParquetStore, list[str]],
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        tmp_path: Path,
    ) -> None:
        """A strategy without parameter_space raises SweepConfigurationError."""

        class NoParamSpaceStrategy(BaseStrategy):
            @property
            def name(self) -> str:
                return "no_params"

            @property
            def timeframe(self) -> str:
                return "5 mins"

            @property
            def min_warmup_bars(self) -> int:
                return 10

            def generate_signals(self, data: pd.DataFrame) -> dict:
                return {
                    "signal": 0,
                    "confidence": 0.0,
                    "target_position_size": 0.0,
                    "metadata": {"stop_loss_price": 99.0, "take_profit_price": 101.0},
                }

            def on_fill(self, fill_event: dict) -> None:
                return None

        store, _ = populated_store
        engine = SweepEngine(
            system_config=system_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            with pytest.raises(SweepConfigurationError, match="parameter_space"):
                engine.run_sweep(
                    strategy_class=NoParamSpaceStrategy,
                    symbols=["AAPL"],
                    bar_size="5 mins",
                    sec_type="STK",
                )
        finally:
            os.chdir(original_cwd)
