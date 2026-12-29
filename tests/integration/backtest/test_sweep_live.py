"""Live connection integration test for the Vectorbt Screener pipeline.

Uses a real IBKR TWS/IB Gateway paper connection to:
  1. Download actual price data for a single equity via StandaloneDownloadService
  2. Execute a minimal parameter sweep (2 parameters, small grid)
  3. Verify the full pipeline produces valid JSON output with real market prices

Prerequisites
-------------
* Paper TWS or IB Gateway must be running on host/port from config/config.yaml
  (default: 127.0.0.1:7497, paper mode).
* The paper account must have market data subscriptions for US equities (AAPL).
* No other process may be connected with the same ``client_id_paper``.

Running manually
----------------
    pytest tests/integration/backtest/test_sweep_live.py -v --run-live

Or via environment variable:
    IBKR_LIVE_TESTS=1 pytest tests/integration/backtest/test_sweep_live.py -v

Requirement Trace: Req 2.1, 4.2, 9.1
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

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
    load_sweep_config,
)
from src.backtest.vectorbt_screener import SweepEngine, SweepOutput
from src.core.config import SystemConfig, load_and_validate_config
from src.core.errors import IBKRConnectionError
from src.core.request_ids import RequestIdDispenser
from src.data.historical.download_service import StandaloneDownloadService
from src.data.historical.models import EquitySpec
from src.data.historical.parquet_store import ParquetStore
from src.strategy.base import BaseStrategy


# ---------------------------------------------------------------------------
# Markers — auto-skipped unless --run-live or IBKR_LIVE_TESTS=1
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.live_connection


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_CONFIG_PATH: Path = Path("config/config.yaml")
_SYMBOL: str = "AAPL"
_SEC_TYPE: str = "STK"
_BAR_SIZE: str = "5 mins"


# ---------------------------------------------------------------------------
# Test Strategy — minimal SMA crossover for live sweep
# ---------------------------------------------------------------------------


class _LiveTestStrategy(BaseStrategy):
    """Minimal deterministic strategy for live integration testing.

    Uses a 2x2 parameter grid (4 combinations) to keep execution fast.
    """

    name = "live_test_sma_crossover"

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


# 2x2 grid = 4 combinations (minimal for speed)
_LiveTestStrategy.parameter_space = ParameterSpace(
    parameters={
        "fast_period": ParamRange(start=5, stop=10, step=5),
        "slow_period": ParamRange(start=20, stop=25, step=5),
    },
    indicators=[
        IndicatorDef(func="sma", input_col="close", param_key="fast_period", output_name="sma_fast"),
        IndicatorDef(func="sma", input_col="close", param_key="slow_period", output_name="sma_slow"),
    ],
    entry_rule=CrossAbove(indicator_a="sma_fast", indicator_b="sma_slow"),
    exit_rule=CrossBelow(indicator_a="sma_fast", indicator_b="sma_slow"),
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _load_system_config() -> SystemConfig:
    """Load the real system config from config/config.yaml."""
    return load_and_validate_config(_CONFIG_PATH)


def _download_data(config: SystemConfig, storage_root: Path, metadata_db_path: Path) -> None:
    """Download real AAPL 5-min data for the past 5 trading days.

    Uses StandaloneDownloadService with the real IBKR connection.
    Raises IBKRConnectionError if TWS is unreachable.
    """
    live_state_db_path = storage_root / "live_state.sqlite"
    request_id_dispenser = RequestIdDispenser(start_id=5000)

    specs = [
        EquitySpec(
            sec_type="STK",
            symbol=_SYMBOL,
            exchange="SMART",
            primary_exchange="NASDAQ",
            currency="USD",
        ),
    ]

    # Request last 5 trading days for sufficient bar count (> 30 warmup bars)
    end_date = datetime.now(tz=UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start_date = end_date - timedelta(days=7)

    service = StandaloneDownloadService(
        ibkr_config=config.ibkr,
        storage_root=storage_root,
        metadata_db_path=metadata_db_path,
        live_state_db_path=live_state_db_path,
        request_id_dispenser=request_id_dispenser,
    )

    service.run_batch(
        specs=specs,
        bar_size=_BAR_SIZE,
        start_date=start_date,
        end_date=end_date,
    )


def _make_sweep_config(tmp_path: Path) -> Path:
    """Write a minimal sweep config YAML for the live test."""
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
            "top_n": 2,
            "max_grid_size": 10000,
            "max_memory_mb": 2048,
        },
        "pruning": {
            "min_trades": 1,
            "min_sharpe": -100.0,
        },
    }
    config_path = tmp_path / "sweep_config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")
    return config_path


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestLiveSweepPipeline:
    """Full end-to-end sweep using real IBKR market data."""

    def test_live_sweep_produces_valid_output(self, tmp_path: Path) -> None:
        """Download real data → run sweep → validate JSON output.

        This test exercises the COMPLETE production path:
        1. Connect to real TWS paper instance
        2. Download AAPL 5-min bars via StandaloneDownloadService
        3. Read from real ParquetStore
        4. Run SweepEngine with real market prices
        5. Validate output JSON via SweepOutput Pydantic model
        """
        config = _load_system_config()

        # Set up storage paths in tmp_path
        storage_root = tmp_path / "historical"
        storage_root.mkdir()
        metadata_db_path = storage_root / "metadata.sqlite"

        # Step 1: Download real market data
        try:
            _download_data(config, storage_root, metadata_db_path)
        except IBKRConnectionError as exc:
            pytest.skip(f"No TWS connection available: {exc.message}")

        # Step 2: Verify data was written to ParquetStore
        store = ParquetStore(storage_root)
        df = store.read(symbol=_SYMBOL, sec_type=_SEC_TYPE, bar_size=_BAR_SIZE)

        if df is None or len(df) < 30:
            pytest.skip(
                f"Insufficient data downloaded for {_SYMBOL}: "
                f"got {len(df) if df is not None else 0} bars, need >= 30. "
                "Market may have been closed during the requested period."
            )

        # Verify data matches canonical IBKR schema
        assert isinstance(df.index, pd.DatetimeIndex), "Index must be DatetimeIndex"
        assert df.index.tz is not None, "Index must be timezone-aware (UTC)"
        expected_cols = {"open", "high", "low", "close", "volume"}
        assert expected_cols.issubset(set(df.columns)), f"Missing columns: {expected_cols - set(df.columns)}"

        # All OHLCV values must be float64
        for col in expected_cols:
            assert df[col].dtype == np.float64, f"Column '{col}' must be float64, got {df[col].dtype}"

        # Step 3: Build sweep config and construct engine
        sweep_config_path = _make_sweep_config(tmp_path)
        sweep_config = load_sweep_config(sweep_config_path)

        # Override system config storage path to use tmp
        config_override = {
            "ibkr": config.ibkr.model_dump(),
            "storage": {
                "historical_data_path": str(storage_root),
                "strategy_registry_db": str(tmp_path / "registry.sqlite"),
                "live_state_db": str(tmp_path / "live_state.sqlite"),
                "audit_db": str(tmp_path / "audit.sqlite"),
                "log_dir": str(tmp_path / "logs"),
            },
            "risk": config.risk.model_dump(),
            "capital": config.capital.model_dump(),
            "backtest": config.backtest.model_dump(),
            "llm": config.llm.model_dump(),
            "strategy": config.strategy.model_dump(),
            "drift": config.drift.model_dump(),
            "logging": config.logging.model_dump(),
            "notifications": config.notifications.model_dump(),
            "shutdown": config.shutdown.model_dump(),
            "execution": config.execution.model_dump(),
            "data": config.data.model_dump(),
        }
        test_config = SystemConfig.model_validate(config_override)

        engine = SweepEngine(
            system_config=test_config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        # Step 4: Run the sweep
        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_path)
        try:
            results = engine.run_sweep(
                strategy_class=_LiveTestStrategy,
                symbols=[_SYMBOL],
                bar_size=_BAR_SIZE,
                sec_type=_SEC_TYPE,
            )
        finally:
            os.chdir(original_cwd)

        # Step 5: Validate output
        assert _SYMBOL in results, f"Expected {_SYMBOL} in results, got: {list(results.keys())}"
        output_path = tmp_path / results[_SYMBOL]
        assert output_path.exists(), f"Output file does not exist: {output_path}"

        # Parse and validate via Pydantic model
        raw_json = json.loads(output_path.read_text(encoding="utf-8"))
        parsed = SweepOutput.model_validate(raw_json)

        # Metadata validation
        assert parsed.metadata.strategy_name == "live_test_sma_crossover"
        assert parsed.metadata.symbol == _SYMBOL
        assert parsed.metadata.bar_size == _BAR_SIZE
        assert parsed.metadata.sec_type == _SEC_TYPE
        assert parsed.metadata.total_combinations == 4  # 2x2 grid
        assert parsed.metadata.oos_split_ratio > 0.0

        # Source hash must be valid SHA-256
        assert re.fullmatch(r"[0-9a-f]{64}", parsed.metadata.source_hash) is not None

        # Timestamp must be a valid ISO datetime
        parsed_ts = datetime.fromisoformat(parsed.metadata.timestamp)
        assert parsed_ts.tzinfo is not None

    def test_live_data_has_realistic_ohlc_values(self, tmp_path: Path) -> None:
        """Verify downloaded AAPL data has realistic equity price values.

        Confirms that real market data passes through the pipeline correctly
        (not synthetic/garbage values).
        """
        config = _load_system_config()

        storage_root = tmp_path / "historical"
        storage_root.mkdir()
        metadata_db_path = storage_root / "metadata.sqlite"

        try:
            _download_data(config, storage_root, metadata_db_path)
        except IBKRConnectionError as exc:
            pytest.skip(f"No TWS connection available: {exc.message}")

        store = ParquetStore(storage_root)
        df = store.read(symbol=_SYMBOL, sec_type=_SEC_TYPE, bar_size=_BAR_SIZE)

        if df is None or len(df) == 0:
            pytest.skip("No data downloaded — market may have been closed.")

        # AAPL trades above $50 (sanity check for real equity data)
        assert df["close"].min() > 50.0, (
            f"AAPL close prices suspiciously low: min={df['close'].min():.2f}. Expected > $50 for real market data."
        )

        # AAPL trades below $1000 (sanity check — no absurd values)
        assert df["close"].max() < 1000.0, (
            f"AAPL close prices suspiciously high: max={df['close'].max():.2f}. Expected < $1000 for real market data."
        )

        # OHLC consistency: high >= low for all bars
        assert (df["high"] >= df["low"]).all(), "High must be >= Low for all bars"

        # Volume must be non-negative for all bars
        assert (df["volume"] >= 0.0).all(), "Volume must be >= 0 for all bars"

        # No NaN values in OHLCV columns
        for col in ("open", "high", "low", "close", "volume"):
            assert not df[col].isna().any(), f"Column '{col}' contains NaN values"
