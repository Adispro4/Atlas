"""Unit tests for date range persistence in SweepMetadata and ZiplinePortfolioEngine.

Validates: Pre-Task 0.4 — date range fields serialize/deserialize correctly,
_write_results() includes dates in output JSON, and registry DB rows include
data_start_date/data_end_date in metrics_json.

Requirement Trace: Req 5.3 (is_period/oos_period in discard metadata)
"""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import numpy as np
import pytest

from src.backtest.vectorbt_screener import SweepEngine, SweepMetadata, SweepOutput
from src.backtest.zipline_portfolio_engine import ZiplinePortfolioEngine, ZiplineSimOutput


if TYPE_CHECKING:
    from pathlib import Path


# ── Helpers ───────────────────────────────────────────────────────────────────


def _make_sweep_metadata_with_dates(
    start_date: str | None = "2021-01-04T00:00:00+00:00",
    end_date: str | None = "2024-06-28T00:00:00+00:00",
) -> SweepMetadata:
    """Create a SweepMetadata instance with date fields populated."""
    return SweepMetadata(
        strategy_name="test_strategy",
        symbol="AAPL",
        bar_size="5 mins",
        sec_type="STK",
        source_hash="abc123def456",
        timestamp="2024-07-01T12:00:00+00:00",
        oos_split_ratio=0.3,
        total_combinations=500,
        grid_batches=3,
        data_start_date=start_date,
        data_end_date=end_date,
    )


def _make_sweep_metadata_without_dates() -> SweepMetadata:
    """Create a SweepMetadata instance with date fields as None (backward compat)."""
    return SweepMetadata(
        strategy_name="test_strategy",
        symbol="AAPL",
        bar_size="5 mins",
        sec_type="STK",
        source_hash="abc123def456",
        timestamp="2024-07-01T12:00:00+00:00",
        oos_split_ratio=0.3,
        total_combinations=500,
        grid_batches=3,
    )


def _make_mock_system_config() -> MagicMock:
    """Create a minimal mock SystemConfig for SweepEngine."""
    config = MagicMock()
    config.backtest.default_slippage_bps = 2
    config.backtest.oos_split_ratio = 0.3
    config.backtest.transaction_costs = {}
    config.storage.strategy_registry_db = "./research/strategy_registry.sqlite"
    return config


def _init_test_registry_db(db_path: Path) -> None:
    """Initialize a minimal strategy registry DB for testing."""
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS strategies (
                strategy_name TEXT PRIMARY KEY,
                source_hash TEXT NOT NULL,
                optimized_parameters TEXT,
                oos_split_ratio REAL,
                oos_bar_count INTEGER,
                is_bar_count INTEGER,
                timestamp TEXT NOT NULL,
                status TEXT NOT NULL,
                metrics_json TEXT,
                backtest_assumptions TEXT DEFAULT NULL
            )"""
        )
        conn.commit()


# ── Tests: SweepMetadata serialization with dates ─────────────────────────────


class TestSweepMetadataDateRange:
    """Tests for data_start_date and data_end_date fields on SweepMetadata."""

    def test_serialize_with_dates_present(self) -> None:
        """SweepMetadata with explicit dates serializes both fields to JSON."""
        metadata = _make_sweep_metadata_with_dates(
            start_date="2021-01-04T00:00:00+00:00",
            end_date="2024-06-28T00:00:00+00:00",
        )
        data = json.loads(metadata.model_dump_json())

        assert data["data_start_date"] == "2021-01-04T00:00:00+00:00"
        assert data["data_end_date"] == "2024-06-28T00:00:00+00:00"

    def test_serialize_with_dates_none(self) -> None:
        """SweepMetadata with None dates serializes both fields as null."""
        metadata = _make_sweep_metadata_without_dates()
        data = json.loads(metadata.model_dump_json())

        assert data["data_start_date"] is None
        assert data["data_end_date"] is None

    def test_deserialize_with_dates_present(self) -> None:
        """SweepMetadata round-trips through JSON with explicit dates intact."""
        original = _make_sweep_metadata_with_dates()
        json_str = original.model_dump_json()
        restored = SweepMetadata.model_validate_json(json_str)

        assert restored.data_start_date == "2021-01-04T00:00:00+00:00"
        assert restored.data_end_date == "2024-06-28T00:00:00+00:00"

    def test_deserialize_with_dates_none(self) -> None:
        """SweepMetadata round-trips through JSON with None dates (backward compat)."""
        original = _make_sweep_metadata_without_dates()
        json_str = original.model_dump_json()
        restored = SweepMetadata.model_validate_json(json_str)

        assert restored.data_start_date is None
        assert restored.data_end_date is None

    def test_deserialize_missing_date_fields_backward_compat(self) -> None:
        """SweepMetadata created from JSON without date fields defaults to None.

        This validates backward compatibility with existing JSON outputs from
        prior sweep runs that predate the date range addition.
        """
        json_without_dates = json.dumps(
            {
                "strategy_name": "old_strategy",
                "symbol": "MSFT",
                "bar_size": "5 mins",
                "sec_type": "STK",
                "source_hash": "oldhash123",
                "timestamp": "2023-06-15T10:00:00+00:00",
                "oos_split_ratio": 0.3,
                "total_combinations": 200,
                "grid_batches": 1,
            }
        )
        restored = SweepMetadata.model_validate_json(json_without_dates)

        assert restored.data_start_date is None
        assert restored.data_end_date is None
        assert restored.strategy_name == "old_strategy"

    def test_sweep_output_includes_dates_in_metadata(self) -> None:
        """SweepOutput serialization includes date fields from metadata."""
        metadata = _make_sweep_metadata_with_dates()
        output = SweepOutput(metadata=metadata, results=[])
        data = json.loads(output.model_dump_json())

        assert data["metadata"]["data_start_date"] == "2021-01-04T00:00:00+00:00"
        assert data["metadata"]["data_end_date"] == "2024-06-28T00:00:00+00:00"


# ── Tests: _write_results() includes dates in output JSON ─────────────────────


class TestWriteResultsDateRange:
    """Tests that SweepEngine._write_results() passes dates to SweepMetadata."""

    def test_write_results_includes_dates(self, tmp_path: Path) -> None:
        """_write_results() with start/end dates produces JSON with date fields."""
        config = _make_mock_system_config()
        sweep_config = MagicMock()
        parquet_store = MagicMock()
        engine = SweepEngine(
            system_config=config,
            sweep_config=sweep_config,
            parquet_store=parquet_store,
        )

        start_dt = datetime(2021, 1, 4, tzinfo=UTC)
        end_dt = datetime(2024, 6, 28, tzinfo=UTC)

        # Patch the output directory to use tmp_path
        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(tmp_path)

            result_path = engine._write_results(
                results=[],
                source_hash="testhash",
                strategy_name="test_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                total_combinations=100,
                grid_batches=2,
                start_date=start_dt,
                end_date=end_dt,
            )

            # Read inside the chdir context so relative path resolves correctly
            data = json.loads(result_path.read_text(encoding="utf-8"))

        assert data["metadata"]["data_start_date"] == "2021-01-04T00:00:00+00:00"
        assert data["metadata"]["data_end_date"] == "2024-06-28T00:00:00+00:00"

    def test_write_results_none_dates(self, tmp_path: Path) -> None:
        """_write_results() with None dates produces JSON with null date fields."""
        config = _make_mock_system_config()
        sweep_config = MagicMock()
        parquet_store = MagicMock()
        engine = SweepEngine(
            system_config=config,
            sweep_config=sweep_config,
            parquet_store=parquet_store,
        )

        with pytest.MonkeyPatch.context() as mp:
            mp.chdir(tmp_path)

            result_path = engine._write_results(
                results=[],
                source_hash="testhash",
                strategy_name="test_strat",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                total_combinations=100,
                grid_batches=2,
                start_date=None,
                end_date=None,
            )

            # Read inside the chdir context so relative path resolves correctly
            data = json.loads(result_path.read_text(encoding="utf-8"))

        assert data["metadata"]["data_start_date"] is None
        assert data["metadata"]["data_end_date"] is None


# ── Tests: Registry DB includes dates in metrics_json ─────────────────────────


class TestRegistryDbDateRange:
    """Tests that _persist_to_registry() includes date range in metrics_json."""

    def test_registry_metrics_json_includes_dates(self, tmp_path: Path) -> None:
        """Registry DB row contains data_start_date and data_end_date in metrics_json."""
        db_path = tmp_path / "strategy_registry.sqlite"
        _init_test_registry_db(db_path)

        # Build a minimal ZiplinePortfolioEngine with mocked config
        config = _make_mock_system_config()
        config.backtest.oos_split_ratio = 0.3

        engine = ZiplinePortfolioEngine.__new__(ZiplinePortfolioEngine)
        engine._system_config = config

        # Create a mock strategy
        mock_strategy = MagicMock()
        mock_strategy.name = "test_strategy"
        mock_strategy.timeframe = "5 mins"
        mock_strategy.parameters = {"fast_period": 10, "slow_period": 30}

        # Create a mock sim_output with equity curve
        sim_output = MagicMock(spec=ZiplineSimOutput)
        sim_output.per_strategy_equity_curves = {
            "test_strategy": np.array([100000.0, 100500.0, 101000.0, 100800.0, 101200.0]),
        }
        sim_output.per_strategy_close = {}
        sim_output.trade_records = {}
        sim_output.trade_pnls = {}

        per_strategy_metrics = {
            "test_strategy": {"sharpe": 1.5, "max_drawdown": -0.02},
        }

        engine._persist_to_registry(
            db_path=db_path,
            strategies=[mock_strategy],
            per_strategy_metrics=per_strategy_metrics,
            sim_output=sim_output,
            data_start_date="2021-01-04T00:00:00+00:00",
            data_end_date="2024-06-28T00:00:00+00:00",
        )

        # Read back and verify
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                ("test_strategy",),
            ).fetchone()

        assert row is not None
        metrics_data = json.loads(row[0])
        assert metrics_data["data_start_date"] == "2021-01-04T00:00:00+00:00"
        assert metrics_data["data_end_date"] == "2024-06-28T00:00:00+00:00"
        # Structured format: metrics are inside is_metrics / oos_metrics sub-dicts
        assert "is_metrics" in metrics_data
        assert "oos_metrics" in metrics_data

    def test_registry_metrics_json_none_dates(self, tmp_path: Path) -> None:
        """Registry DB row contains null dates when no dates provided."""
        db_path = tmp_path / "strategy_registry.sqlite"
        _init_test_registry_db(db_path)

        config = _make_mock_system_config()
        config.backtest.oos_split_ratio = 0.3

        engine = ZiplinePortfolioEngine.__new__(ZiplinePortfolioEngine)
        engine._system_config = config

        mock_strategy = MagicMock()
        mock_strategy.name = "no_dates_strategy"
        mock_strategy.timeframe = "5 mins"
        mock_strategy.parameters = {"period": 14}

        sim_output = MagicMock(spec=ZiplineSimOutput)
        sim_output.per_strategy_equity_curves = {
            "no_dates_strategy": np.array([100000.0, 99500.0, 100200.0]),
        }
        sim_output.per_strategy_close = {}
        sim_output.trade_records = {}
        sim_output.trade_pnls = {}

        per_strategy_metrics = {
            "no_dates_strategy": {"sharpe": 0.8},
        }

        engine._persist_to_registry(
            db_path=db_path,
            strategies=[mock_strategy],
            per_strategy_metrics=per_strategy_metrics,
            sim_output=sim_output,
            data_start_date=None,
            data_end_date=None,
        )

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                ("no_dates_strategy",),
            ).fetchone()

        assert row is not None
        metrics_data = json.loads(row[0])
        assert metrics_data["data_start_date"] is None
        assert metrics_data["data_end_date"] is None
        # Structured format: metrics are inside is_metrics / oos_metrics sub-dicts
        assert "is_metrics" in metrics_data
        assert "oos_metrics" in metrics_data

    def test_registry_metrics_json_preserves_all_metrics_alongside_dates(self, tmp_path: Path) -> None:
        """Date fields are additive — they don't overwrite or drop existing metrics."""
        db_path = tmp_path / "strategy_registry.sqlite"
        _init_test_registry_db(db_path)

        config = _make_mock_system_config()
        config.backtest.oos_split_ratio = 0.3

        engine = ZiplinePortfolioEngine.__new__(ZiplinePortfolioEngine)
        engine._system_config = config

        mock_strategy = MagicMock()
        mock_strategy.name = "full_metrics_strategy"
        mock_strategy.timeframe = "5 mins"
        mock_strategy.parameters = {}

        sim_output = MagicMock(spec=ZiplineSimOutput)
        sim_output.per_strategy_equity_curves = {
            "full_metrics_strategy": np.array([100000.0, 101000.0]),
        }
        sim_output.per_strategy_close = {}
        sim_output.trade_records = {}
        sim_output.trade_pnls = {}

        metrics = {
            "sharpe": 2.1,
            "sortino": 3.0,
            "max_drawdown": -0.05,
            "calmar": 1.8,
            "win_rate": 0.65,
            "profit_factor": 2.5,
        }
        per_strategy_metrics = {"full_metrics_strategy": metrics}

        engine._persist_to_registry(
            db_path=db_path,
            strategies=[mock_strategy],
            per_strategy_metrics=per_strategy_metrics,
            sim_output=sim_output,
            data_start_date="2022-03-01T00:00:00+00:00",
            data_end_date="2024-12-31T00:00:00+00:00",
        )

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                ("full_metrics_strategy",),
            ).fetchone()

        assert row is not None
        metrics_data = json.loads(row[0])

        # Structured format: metrics are inside is_metrics / oos_metrics sub-dicts
        assert "is_metrics" in metrics_data
        assert "oos_metrics" in metrics_data

        # Dates present at top level
        assert metrics_data["data_start_date"] == "2022-03-01T00:00:00+00:00"
        assert metrics_data["data_end_date"] == "2024-12-31T00:00:00+00:00"
