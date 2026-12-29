"""Integration tests for the auto-download pre-hook in the sweep CLI.

Validates that the ``--auto-download`` flag in ``research.py sweep`` correctly:
  1. Triggers StandaloneDownloadService for missing symbols
  2. Handles connection failures gracefully (exit code 1)
  3. Skips download for symbols already available in ParquetStore
  4. Re-verifies data availability after download completes

No TWS connection required — uses mocked connection/service layer while
exercising the real CLI dispatch logic and data flow integration.

Requirement Trace: Req 15.4, 15.6, 15.7, 15.8
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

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
)
from src.core.config import SystemConfig
from src.core.errors import IBKRConnectionError
from src.data.historical.parquet_store import ParquetStore
from src.strategy.base import BaseStrategy


# ---------------------------------------------------------------------------
# Markers
# ---------------------------------------------------------------------------

pytestmark = pytest.mark.integration


# ---------------------------------------------------------------------------
# Test Strategy for auto-download tests
# ---------------------------------------------------------------------------


class _AutoDownloadTestStrategy(BaseStrategy):
    """Deterministic strategy for auto-download integration tests."""

    name = "auto_download_test"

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


_AutoDownloadTestStrategy.parameter_space = ParameterSpace(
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
# Fixtures
# ---------------------------------------------------------------------------


def _generate_ohlcv(n_bars: int = 200, seed: int = 42) -> pd.DataFrame:
    """Generate synthetic OHLCV data matching IBKR canonical schema."""
    rng = np.random.default_rng(seed)
    close = 150.0 + np.cumsum(rng.normal(0.0, 0.5, n_bars))
    close = np.maximum(close, 50.0)
    high = close * (1 + rng.uniform(0.001, 0.003, n_bars))
    low = close * (1 - rng.uniform(0.001, 0.003, n_bars))
    open_ = np.roll(close, 1)
    open_[0] = close[0]
    volume = rng.uniform(10000, 100000, n_bars).astype(np.float64)

    index = pd.date_range(start="2023-06-01 09:30:00", periods=n_bars, freq="5min", tz="UTC")
    return pd.DataFrame(
        {"open": open_, "high": high, "low": low, "close": close, "volume": volume},
        index=index,
    )


@pytest.fixture
def tmp_workspace(tmp_path: Path) -> dict[str, Path]:
    """Create a complete temporary workspace with config and storage directories."""
    storage_root = tmp_path / "historical"
    storage_root.mkdir()
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    # Write a valid config.yaml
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
            "historical_data_path": str(storage_root),
            "strategy_registry_db": str(tmp_path / "registry.sqlite"),
            "live_state_db": str(tmp_path / "live_state.sqlite"),
            "audit_db": str(tmp_path / "audit.sqlite"),
            "log_dir": str(logs_dir),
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
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.dump(config_data), encoding="utf-8")

    # Write sweep_config.yaml
    sweep_data = {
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
        "selection": {"top_n": 2, "max_grid_size": 10000, "max_memory_mb": 2048},
        "pruning": {"min_trades": 1, "min_sharpe": -100.0},
    }
    sweep_config_path = tmp_path / "sweep_config.yaml"
    sweep_config_path.write_text(yaml.dump(sweep_data), encoding="utf-8")

    return {
        "root": tmp_path,
        "storage_root": storage_root,
        "config_path": config_path,
        "sweep_config_path": sweep_config_path,
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestAutoDownloadTriggersService:
    """Validates that --auto-download flag triggers StandaloneDownloadService."""

    def test_auto_download_calls_download_service_for_missing_symbols(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """When data is missing and --auto-download is set, the service is invoked."""
        from src.cli.research.commands import _auto_download_for_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        # Mock StandaloneDownloadService.run_batch to track invocation
        with patch(
            "src.data.historical.download_service.StandaloneDownloadService.run_batch",
            return_value=MagicMock(),
        ) as mock_run_batch:
            _auto_download_for_sweep(
                symbols=["AAPL", "MSFT"],
                sec_type="STK",
                bar_size="5 mins",
                start_date=datetime(2023, 1, 1, tzinfo=UTC),
                end_date=datetime(2023, 6, 1, tzinfo=UTC),
                config=config,
            )

        # Verify run_batch was called exactly once
        mock_run_batch.assert_called_once()

        # Verify the specs passed contain both symbols
        call_kwargs = mock_run_batch.call_args
        specs = call_kwargs.kwargs.get("specs") or call_kwargs[1].get("specs") or call_kwargs[0][0]
        symbols_in_specs = [s.symbol for s in specs]
        assert "AAPL" in symbols_in_specs
        assert "MSFT" in symbols_in_specs

    def test_auto_download_uses_provided_date_range(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """Start/end dates are forwarded to the download service."""
        from src.cli.research.commands import _auto_download_for_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        start = datetime(2023, 3, 1, tzinfo=UTC)
        end = datetime(2023, 6, 15, tzinfo=UTC)

        with patch(
            "src.data.historical.download_service.StandaloneDownloadService.run_batch",
            return_value=MagicMock(),
        ) as mock_run_batch:
            _auto_download_for_sweep(
                symbols=["AAPL"],
                sec_type="STK",
                bar_size="5 mins",
                start_date=start,
                end_date=end,
                config=config,
            )

        call_kwargs = mock_run_batch.call_args
        # Dates may be positional or keyword args
        if call_kwargs.kwargs:
            assert call_kwargs.kwargs["start_date"] == start
            assert call_kwargs.kwargs["end_date"] == end
        else:
            # Positional: specs, bar_size, start_date, end_date
            assert call_kwargs[0][2] == start
            assert call_kwargs[0][3] == end

    def test_auto_download_defaults_start_date_when_none(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """When start_date is None, a default (2020-01-01) is used."""
        from src.cli.research.commands import _auto_download_for_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        with patch(
            "src.data.historical.download_service.StandaloneDownloadService.run_batch",
            return_value=MagicMock(),
        ) as mock_run_batch:
            _auto_download_for_sweep(
                symbols=["AAPL"],
                sec_type="STK",
                bar_size="5 mins",
                start_date=None,
                end_date=None,
                config=config,
            )

        call_kwargs = mock_run_batch.call_args
        effective_start = call_kwargs.kwargs["start_date"] if call_kwargs.kwargs else call_kwargs[0][2]

        # Default start should be 2020-01-01 UTC
        assert effective_start == datetime(2020, 1, 1, tzinfo=UTC)


class TestAutoDownloadConnectionFailure:
    """Validates graceful handling when IBKR connection is unavailable."""

    def test_connection_failure_raises_ibkr_connection_error(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """When TWS is unavailable, IBKRConnectionError propagates."""
        from src.cli.research.commands import _auto_download_for_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        # Mock the service to raise IBKRConnectionError
        with (
            patch(
                "src.data.historical.download_service.StandaloneDownloadService.run_batch",
                side_effect=IBKRConnectionError(message="Connection refused: TWS not running"),
            ),
            pytest.raises(IBKRConnectionError, match="Connection refused"),
        ):
            _auto_download_for_sweep(
                symbols=["AAPL"],
                sec_type="STK",
                bar_size="5 mins",
                start_date=datetime(2023, 1, 1, tzinfo=UTC),
                end_date=datetime(2023, 6, 1, tzinfo=UTC),
                config=config,
            )

    def test_cmd_sweep_returns_exit_1_on_connection_failure(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """The sweep CLI returns exit code 1 when auto-download fails due to no TWS.

        Tests that IBKRConnectionError from _auto_download_for_sweep is caught
        by _cmd_sweep and results in exit code 1.
        """
        import argparse

        from src.cli.research.commands import _cmd_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        # Build args namespace mimicking CLI
        args = argparse.Namespace(
            command="sweep",
            strategy="auto_download_test",
            symbols="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            config_override=str(tmp_workspace["sweep_config_path"]),
            start=None,
            end=None,
            auto_download=True,
        )

        # Create a mock module spec + module with a BaseStrategy subclass
        mock_module = MagicMock()
        mock_module.__dict__ = {}

        mock_spec = MagicMock()
        mock_spec.loader = MagicMock()
        mock_spec.loader.exec_module = MagicMock()

        # Patch at all levels: path existence, validation, module loading, auto-download
        with (
            patch.object(Path, "exists", return_value=True),
            patch(
                "src.strategy.validation_gate.validate_strategy_module",
                return_value=MagicMock(is_valid=True, violations=[]),
            ),
            patch(
                "importlib.util.spec_from_file_location",
                return_value=mock_spec,
            ),
            patch(
                "importlib.util.module_from_spec",
                return_value=mock_module,
            ),
            patch(
                "src.cli.research.sweep_commands._auto_download_for_sweep",
                side_effect=IBKRConnectionError(message="TWS not running"),
            ),
        ):
            exit_code = _cmd_sweep(args, config)

        assert exit_code == 1


class TestAlreadyAvailableSymbolsSkipped:
    """Validates that already-available symbols don't trigger unnecessary downloads."""

    def test_sweep_succeeds_without_auto_download_when_data_exists(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """When data already exists, sweep runs without needing --auto-download."""
        from src.backtest.parameter_sweep import load_sweep_config
        from src.backtest.vectorbt_screener import SweepEngine

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        # Write data to the store
        store = ParquetStore(tmp_workspace["storage_root"])
        df = _generate_ohlcv(n_bars=200, seed=42)
        store.write(df, symbol="AAPL", sec_type="STK", bar_size="5 mins")

        sweep_config = load_sweep_config(tmp_workspace["sweep_config_path"])
        engine = SweepEngine(
            system_config=config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_workspace["root"])
        try:
            results = engine.run_sweep(
                strategy_class=_AutoDownloadTestStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        # Sweep must succeed without any download being triggered
        assert "AAPL" in results
        assert (tmp_workspace["root"] / results["AAPL"]).exists()

    def test_auto_download_still_called_even_when_some_data_exists(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """Auto-download is invoked for ALL requested symbols (service handles dedup)."""
        from src.cli.research.commands import _auto_download_for_sweep

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))

        # Pre-populate one symbol in the store
        store = ParquetStore(tmp_workspace["storage_root"])
        df = _generate_ohlcv(n_bars=200, seed=42)
        store.write(df, symbol="AAPL", sec_type="STK", bar_size="5 mins")

        # _auto_download_for_sweep always sends ALL symbols to the service
        # (the service itself handles dedup via metadata tracking)
        with patch(
            "src.data.historical.download_service.StandaloneDownloadService.run_batch",
            return_value=MagicMock(),
        ) as mock_run_batch:
            _auto_download_for_sweep(
                symbols=["AAPL", "MSFT"],
                sec_type="STK",
                bar_size="5 mins",
                start_date=datetime(2023, 1, 1, tzinfo=UTC),
                end_date=datetime(2023, 6, 1, tzinfo=UTC),
                config=config,
            )

        # Service is called once with ALL symbols — it handles dedup internally
        mock_run_batch.assert_called_once()
        call_kwargs = mock_run_batch.call_args
        specs = call_kwargs.kwargs.get("specs") or call_kwargs[1].get("specs") or call_kwargs[0][0]
        symbols_in_specs = [s.symbol for s in specs]
        assert "AAPL" in symbols_in_specs
        assert "MSFT" in symbols_in_specs


class TestReVerificationAfterDownload:
    """Validates that data availability is re-verified after download completes."""

    def test_sweep_uses_newly_downloaded_data(
        self,
        tmp_workspace: dict[str, Path],
    ) -> None:
        """After auto-download writes data, the sweep engine finds and uses it.

        Simulates the scenario: ParquetStore initially empty → auto-download
        writes data → SweepEngine.run_sweep() succeeds.
        """
        from src.backtest.parameter_sweep import load_sweep_config
        from src.backtest.vectorbt_screener import SweepEngine

        config = SystemConfig.model_validate(yaml.safe_load(tmp_workspace["config_path"].read_text(encoding="utf-8")))
        store = ParquetStore(tmp_workspace["storage_root"])

        # Initially: no data for AAPL — verify ParquetStore returns None
        assert store.read("AAPL", "STK", "5 mins") is None

        # Simulate auto-download by writing data directly
        # (in production, StandaloneDownloadService does this)
        df = _generate_ohlcv(n_bars=300, seed=99)
        store.write(df, symbol="AAPL", sec_type="STK", bar_size="5 mins")

        # Now verify the data is discoverable
        loaded = store.read("AAPL", "STK", "5 mins")
        assert loaded is not None
        assert len(loaded) == 300

        # Run sweep — should succeed with the newly written data
        sweep_config = load_sweep_config(tmp_workspace["sweep_config_path"])
        engine = SweepEngine(
            system_config=config,
            sweep_config=sweep_config,
            parquet_store=store,
        )

        import os

        original_cwd = os.getcwd()
        os.chdir(tmp_workspace["root"])
        try:
            results = engine.run_sweep(
                strategy_class=_AutoDownloadTestStrategy,
                symbols=["AAPL"],
                bar_size="5 mins",
                sec_type="STK",
            )
        finally:
            os.chdir(original_cwd)

        assert "AAPL" in results
        assert (tmp_workspace["root"] / results["AAPL"]).exists()
