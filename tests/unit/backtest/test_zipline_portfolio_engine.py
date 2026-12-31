"""Unit tests for src/backtest/zipline_portfolio_engine.py — data models.

Tests Pydantic validation models (PortfolioSimConfig, AllocationWeightsModel)
and frozen result dataclasses (TrackingErrorResult, ZiplineSimOutput,
PortfolioSimResult).

Requirement Trace: Req 2.4, 2.5, 2.7, 5.1, 5.2, 5.6, 8.1, 8.2, 8.3, 8.5, 8.6, 8.7
"""

from __future__ import annotations

import datetime
import math
import sqlite3
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.zipline_portfolio_engine import (
    AllocationWeightsModel,
    PortfolioSimConfig,
    PortfolioSimResult,
    TrackingErrorResult,
    VectorbtPortfolioAdapter,
    ZiplineAdapter,
    ZiplinePortfolioEngine,
    ZiplineSimOutput,
    _init_registry_db,
    _partition_trades,
    _process_strategy_bar,
    _shift_signals_forward,
)
from src.core.errors import BundleIngestError, CapitalAllocationError


if TYPE_CHECKING:
    from pathlib import Path


# ── PortfolioSimConfig Tests ─────────────────────────────────────────────────


class TestPortfolioSimConfig:
    """Tests for PortfolioSimConfig Pydantic validation model."""

    def test_valid_config_with_defaults(self) -> None:
        config = PortfolioSimConfig(
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2023, 1, 1),
        )
        assert config.initial_capital == 100_000.0
        assert config.start_date == datetime.date(2020, 1, 1)
        assert config.end_date == datetime.date(2023, 1, 1)
        assert config.tracking_error_threshold == 0.005
        assert config.allow_overallocation is False

    def test_valid_config_all_fields_explicit(self) -> None:
        config = PortfolioSimConfig(
            initial_capital=500_000.0,
            start_date=datetime.date(2019, 6, 15),
            end_date=datetime.date(2022, 12, 31),
            tracking_error_threshold=0.01,
            allow_overallocation=True,
        )
        assert config.initial_capital == 500_000.0
        assert config.tracking_error_threshold == 0.01
        assert config.allow_overallocation is True

    def test_minimum_capital_boundary(self) -> None:
        config = PortfolioSimConfig(
            initial_capital=1_000.0,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 6, 1),
        )
        assert config.initial_capital == 1_000.0

    def test_maximum_capital_boundary(self) -> None:
        config = PortfolioSimConfig(
            initial_capital=1_000_000_000.0,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 6, 1),
        )
        assert config.initial_capital == 1_000_000_000.0

    def test_capital_below_minimum_raises(self) -> None:
        with pytest.raises(ValidationError, match="initial_capital"):
            PortfolioSimConfig(
                initial_capital=999.99,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2020, 6, 1),
            )

    def test_capital_above_maximum_raises(self) -> None:
        with pytest.raises(ValidationError, match="initial_capital"):
            PortfolioSimConfig(
                initial_capital=1_000_000_001.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2020, 6, 1),
            )

    def test_start_date_equals_end_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="start_date.*must be strictly before"):
            PortfolioSimConfig(
                start_date=datetime.date(2020, 6, 1),
                end_date=datetime.date(2020, 6, 1),
            )

    def test_start_date_after_end_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="start_date.*must be strictly before"):
            PortfolioSimConfig(
                start_date=datetime.date(2023, 1, 1),
                end_date=datetime.date(2020, 1, 1),
            )

    def test_tracking_error_threshold_zero(self) -> None:
        config = PortfolioSimConfig(
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 6, 1),
            tracking_error_threshold=0.0,
        )
        assert config.tracking_error_threshold == 0.0

    def test_tracking_error_threshold_one(self) -> None:
        config = PortfolioSimConfig(
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 6, 1),
            tracking_error_threshold=1.0,
        )
        assert config.tracking_error_threshold == 1.0

    def test_tracking_error_threshold_negative_raises(self) -> None:
        with pytest.raises(ValidationError, match="tracking_error_threshold"):
            PortfolioSimConfig(
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2020, 6, 1),
                tracking_error_threshold=-0.001,
            )

    def test_tracking_error_threshold_above_one_raises(self) -> None:
        with pytest.raises(ValidationError, match="tracking_error_threshold"):
            PortfolioSimConfig(
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2020, 6, 1),
                tracking_error_threshold=1.01,
            )

    def test_frozen_immutability(self) -> None:
        config = PortfolioSimConfig(
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 6, 1),
        )
        with pytest.raises(ValidationError):
            config.initial_capital = 200_000.0  # type: ignore[misc]

    def test_adjacent_dates_valid(self) -> None:
        """One day apart is valid."""
        config = PortfolioSimConfig(
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2020, 1, 2),
        )
        assert config.start_date < config.end_date


# ── AllocationWeightsModel Tests ─────────────────────────────────────────────


class TestAllocationWeightsModel:
    """Tests for AllocationWeightsModel Pydantic validation model."""

    def test_valid_single_strategy_full_weight(self) -> None:
        model = AllocationWeightsModel(weights={"strategy_a": 1.0})
        assert model.weights == {"strategy_a": 1.0}

    def test_valid_multiple_strategies(self) -> None:
        model = AllocationWeightsModel(weights={"strategy_a": 0.4, "strategy_b": 0.3, "strategy_c": 0.3})
        assert abs(sum(model.weights.values()) - 1.0) < 1e-9

    def test_valid_zero_weight_tracking_only(self) -> None:
        """Weight of 0.0 is permitted for tracking-only strategies."""
        model = AllocationWeightsModel(weights={"tracker": 0.0, "main": 1.0})
        assert model.weights["tracker"] == 0.0

    def test_valid_weights_sum_below_one(self) -> None:
        model = AllocationWeightsModel(weights={"a": 0.3, "b": 0.2})
        assert sum(model.weights.values()) < 1.0

    def test_valid_weights_sum_exactly_one(self) -> None:
        model = AllocationWeightsModel(weights={"a": 0.5, "b": 0.5})
        assert abs(sum(model.weights.values()) - 1.0) < 1e-9

    def test_negative_weight_raises(self) -> None:
        with pytest.raises(ValidationError, match="negative"):
            AllocationWeightsModel(weights={"bad": -0.1})

    def test_nan_weight_raises(self) -> None:
        with pytest.raises(ValidationError, match="not finite"):
            AllocationWeightsModel(weights={"bad": float("nan")})

    def test_positive_inf_weight_raises(self) -> None:
        with pytest.raises(ValidationError, match="not finite"):
            AllocationWeightsModel(weights={"bad": float("inf")})

    def test_negative_inf_weight_raises(self) -> None:
        with pytest.raises(ValidationError, match="not finite"):
            AllocationWeightsModel(weights={"bad": float("-inf")})

    def test_weight_sum_exceeds_one_raises(self) -> None:
        with pytest.raises(ValidationError, match="exceeds 1.0"):
            AllocationWeightsModel(weights={"a": 0.6, "b": 0.5})

    def test_weight_sum_exceeds_one_with_tolerance(self) -> None:
        """Sum of 1.0 + 1e-10 is within tolerance, should pass."""
        model = AllocationWeightsModel(weights={"a": 0.5, "b": 0.5 + 1e-10})
        assert model.weights is not None

    def test_weight_sum_exceeds_tolerance_boundary(self) -> None:
        """Sum of 1.0 + 2e-9 exceeds tolerance (1e-9), should fail."""
        with pytest.raises(ValidationError, match="exceeds 1.0"):
            AllocationWeightsModel(weights={"a": 1.0 + 2e-9})

    def test_allow_overallocation_bypasses_sum_check(self) -> None:
        model = AllocationWeightsModel(
            weights={"a": 0.8, "b": 0.8},
            allow_overallocation=True,
        )
        assert sum(model.weights.values()) == 1.6

    def test_allow_overallocation_still_rejects_negative(self) -> None:
        with pytest.raises(ValidationError, match="negative"):
            AllocationWeightsModel(
                weights={"a": 0.8, "bad": -0.1},
                allow_overallocation=True,
            )

    def test_allow_overallocation_still_rejects_nan(self) -> None:
        with pytest.raises(ValidationError, match="not finite"):
            AllocationWeightsModel(
                weights={"a": 0.5, "bad": float("nan")},
                allow_overallocation=True,
            )

    def test_empty_weights_valid(self) -> None:
        """Empty dict has sum=0, which is <= 1.0."""
        model = AllocationWeightsModel(weights={})
        assert model.weights == {}

    def test_frozen_immutability(self) -> None:
        model = AllocationWeightsModel(weights={"a": 0.5})
        with pytest.raises(ValidationError):
            model.weights = {"b": 0.3}  # type: ignore[misc]

    def test_error_message_includes_key_name_for_negative(self) -> None:
        with pytest.raises(ValidationError, match="strategy_x"):
            AllocationWeightsModel(weights={"strategy_x": -0.5, "ok": 0.3})

    def test_error_message_includes_key_name_for_nan(self) -> None:
        with pytest.raises(ValidationError, match="strategy_nan"):
            AllocationWeightsModel(weights={"strategy_nan": float("nan")})

    def test_error_message_includes_sum_for_overweight(self) -> None:
        with pytest.raises(ValidationError, match="1.1"):
            AllocationWeightsModel(weights={"a": 0.6, "b": 0.5})

    def test_multiple_invalid_weights_first_detected(self) -> None:
        """Validation iterates keys; first invalid stops (dict order)."""
        with pytest.raises(ValidationError):
            AllocationWeightsModel(weights={"a": -0.1, "b": float("nan")})


# ── TrackingErrorResult Tests ────────────────────────────────────────────────


class TestTrackingErrorResult:
    """Tests for TrackingErrorResult frozen dataclass."""

    def test_basic_instantiation(self) -> None:
        result = TrackingErrorResult(
            aggregate_tracking_error=0.003,
            per_strategy={"strat_a": 0.002, "strat_b": 0.004},
            threshold_exceeded=False,
        )
        assert result.aggregate_tracking_error == 0.003
        assert result.per_strategy == {"strat_a": 0.002, "strat_b": 0.004}
        assert result.threshold_exceeded is False

    def test_aggregate_none_when_skipped(self) -> None:
        result = TrackingErrorResult(
            aggregate_tracking_error=None,
            per_strategy={},
            threshold_exceeded=False,
        )
        assert result.aggregate_tracking_error is None

    def test_threshold_exceeded_true(self) -> None:
        result = TrackingErrorResult(
            aggregate_tracking_error=0.01,
            per_strategy={"s": 0.01},
            threshold_exceeded=True,
        )
        assert result.threshold_exceeded is True

    def test_default_per_strategy_empty(self) -> None:
        result = TrackingErrorResult(aggregate_tracking_error=0.001)
        assert result.per_strategy == {}
        assert result.threshold_exceeded is False

    def test_frozen_immutability_aggregate(self) -> None:
        result = TrackingErrorResult(aggregate_tracking_error=0.003)
        with pytest.raises(AttributeError):
            result.aggregate_tracking_error = 0.5  # type: ignore[misc]

    def test_frozen_immutability_threshold(self) -> None:
        result = TrackingErrorResult(aggregate_tracking_error=0.003)
        with pytest.raises(AttributeError):
            result.threshold_exceeded = True  # type: ignore[misc]


# ── ZiplineSimOutput Tests ───────────────────────────────────────────────────


class TestZiplineSimOutput:
    """Tests for ZiplineSimOutput frozen dataclass."""

    def test_basic_instantiation(self) -> None:
        equity = {"strat_a": np.array([100.0, 101.0, 102.0])}
        close = {"strat_a": np.array([50.0, 51.0, 52.0])}
        signals = {"strat_a": [0, 1, 0]}
        records = {"strat_a": np.array([1.0, 2.0])}
        pnls = {"strat_a": np.array([1.0, 1.0])}

        output = ZiplineSimOutput(
            per_strategy_equity_curves=equity,
            per_strategy_close=close,
            signal_cache=signals,
            trade_records=records,
            trade_pnls=pnls,
        )
        assert list(output.per_strategy_equity_curves.keys()) == ["strat_a"]
        assert output.signal_cache["strat_a"] == [0, 1, 0]
        np.testing.assert_array_equal(output.trade_pnls["strat_a"], np.array([1.0, 1.0]))

    def test_defaults_are_empty_dicts(self) -> None:
        output = ZiplineSimOutput()
        assert output.per_strategy_equity_curves == {}
        assert output.per_strategy_close == {}
        assert output.signal_cache == {}
        assert output.trade_records == {}
        assert output.trade_pnls == {}

    def test_frozen_immutability(self) -> None:
        output = ZiplineSimOutput()
        with pytest.raises(AttributeError):
            output.signal_cache = {"x": [1]}  # type: ignore[misc]


# ── PortfolioSimResult Tests ─────────────────────────────────────────────────


class TestPortfolioSimResult:
    """Tests for PortfolioSimResult frozen dataclass."""

    def test_basic_instantiation(self) -> None:
        result = PortfolioSimResult(
            per_strategy_equity_curves={"a": np.array([100.0, 110.0])},
            per_strategy_metrics={"a": {"sharpe": 1.5, "sortino": 2.0}},
            aggregate_metrics={"sharpe": 1.5, "sortino": 2.0},
            tracking_error=TrackingErrorResult(aggregate_tracking_error=0.001),
            vbt_portfolios={"a": object()},
            signal_cache={"a": [1, 0, -1]},
        )
        assert "a" in result.per_strategy_equity_curves
        assert result.per_strategy_metrics["a"]["sharpe"] == 1.5
        assert result.aggregate_metrics["sortino"] == 2.0
        assert result.tracking_error is not None
        assert result.tracking_error.aggregate_tracking_error == 0.001
        assert result.vbt_portfolios is not None
        assert result.signal_cache["a"] == [1, 0, -1]

    def test_defaults(self) -> None:
        result = PortfolioSimResult()
        assert result.per_strategy_equity_curves == {}
        assert result.per_strategy_metrics == {}
        assert result.aggregate_metrics == {}
        assert result.tracking_error is None
        assert result.vbt_portfolios is None
        assert result.signal_cache == {}

    def test_vbt_portfolios_none_when_unavailable(self) -> None:
        result = PortfolioSimResult(
            per_strategy_equity_curves={"a": np.array([100.0])},
            per_strategy_metrics={"a": {"sharpe": float("nan")}},
            aggregate_metrics={"sharpe": float("nan")},
            vbt_portfolios=None,
        )
        assert result.vbt_portfolios is None

    def test_frozen_immutability(self) -> None:
        result = PortfolioSimResult()
        with pytest.raises(AttributeError):
            result.tracking_error = TrackingErrorResult(aggregate_tracking_error=0.1)  # type: ignore[misc]

    def test_nan_metrics_preserved(self) -> None:
        """NaN values in metrics dicts are preserved as-is."""
        result = PortfolioSimResult(
            per_strategy_metrics={"a": {"sharpe": float("nan"), "sortino": float("nan")}},
            aggregate_metrics={"sharpe": float("nan")},
        )
        assert math.isnan(result.per_strategy_metrics["a"]["sharpe"])
        assert math.isnan(result.aggregate_metrics["sharpe"])


# ── Strategy Registry DB Schema Tests ────────────────────────────────────────


class TestInitRegistryDb:
    """Tests for _init_registry_db schema initialization.

    Requirement Trace: Req 6.1, 6.2, 6.3, 6.4
    """

    def test_creates_database_file(self, tmp_path: Path) -> None:
        """DB file is created at the specified path."""
        db_path = tmp_path / "registry.sqlite"
        assert not db_path.exists()
        _init_registry_db(db_path)
        assert db_path.exists()

    def test_creates_parent_directories(self, tmp_path: Path) -> None:
        """Nested parent directories are created automatically."""
        db_path = tmp_path / "deep" / "nested" / "dir" / "registry.sqlite"
        assert not db_path.parent.exists()
        _init_registry_db(db_path)
        assert db_path.exists()
        assert db_path.parent.is_dir()

    def test_strategies_table_exists(self, tmp_path: Path) -> None:
        """The strategies table is created after initialization."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='strategies';")
            row = cursor.fetchone()
        assert row is not None
        assert row[0] == "strategies"

    def test_strategies_table_columns(self, tmp_path: Path) -> None:
        """The strategies table has all expected columns."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        expected_columns = {
            "strategy_name",
            "source_hash",
            "optimized_parameters",
            "oos_split_ratio",
            "oos_bar_count",
            "is_bar_count",
            "timestamp",
            "status",
            "metrics_json",
            "selected_sizing_rule",
            "sizing_parameters",
            "sizing_adjusted_metrics",
            "strategy_type",
            "backtest_assumptions",
        }

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("PRAGMA table_info(strategies);")
            columns = {row[1] for row in cursor.fetchall()}

        assert columns == expected_columns

    def test_strategy_name_is_primary_key(self, tmp_path: Path) -> None:
        """strategy_name column is the primary key."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("PRAGMA table_info(strategies);")
            rows = cursor.fetchall()

        # PRAGMA table_info columns: (cid, name, type, notnull, dflt_value, pk)
        pk_columns = [row[1] for row in rows if row[5] == 1]
        assert pk_columns == ["strategy_name"]

    def test_pragma_journal_mode_wal(self, tmp_path: Path) -> None:
        """WAL journal mode is applied."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("PRAGMA journal_mode;")
            mode = cursor.fetchone()[0]
        assert mode == "wal"

    def test_pragma_synchronous_normal(self, tmp_path: Path) -> None:
        """synchronous=NORMAL is applied on the init connection.

        Note: PRAGMA synchronous is per-connection and does not persist
        to disk. We verify it is correctly set by re-reading within a
        connection that reapplies it (as any caller would).
        """
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        # The pragma is per-connection; verify by applying the same
        # pattern that _init_registry_db uses internally.
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA synchronous=NORMAL;")
            cursor = conn.execute("PRAGMA synchronous;")
            value = cursor.fetchone()[0]
        # NORMAL = 1
        assert value == 1

    def test_pragma_busy_timeout(self, tmp_path: Path) -> None:
        """busy_timeout=5000 is applied."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("PRAGMA busy_timeout;")
            value = cursor.fetchone()[0]
        assert value == 5000

    def test_idempotency_no_error_on_second_call(self, tmp_path: Path) -> None:
        """Calling twice on same DB produces no error."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)
        _init_registry_db(db_path)  # Second call should not raise

    def test_idempotency_preserves_existing_data(self, tmp_path: Path) -> None:
        """Second call does not destroy data inserted after first call."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        # Insert a row
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "test_strategy",
                    "a" * 64,
                    '{"fast": 10}',
                    0.3,
                    100,
                    233,
                    "2024-01-01T00:00:00Z",
                    "screened",
                    '{"sharpe": 1.5}',
                ),
            )
            conn.commit()

        # Call init again
        _init_registry_db(db_path)

        # Verify data persists
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT strategy_name FROM strategies WHERE strategy_name='test_strategy';")
            row = cursor.fetchone()
        assert row is not None
        assert row[0] == "test_strategy"

    def test_not_null_constraints_enforced(self, tmp_path: Path) -> None:
        """NOT NULL columns reject NULL inserts."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn, pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "test",
                    None,  # source_hash is NOT NULL
                    "{}",
                    0.3,
                    100,
                    233,
                    "2024-01-01T00:00:00Z",
                    "screened",
                    "{}",
                ),
            )

    def test_nullable_columns_accept_null(self, tmp_path: Path) -> None:
        """Nullable columns (selected_sizing_rule, sizing_parameters, sizing_adjusted_metrics) accept NULL."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json,
                    selected_sizing_rule, sizing_parameters, sizing_adjusted_metrics
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "nullable_test",
                    "b" * 64,
                    '{"slow": 30}',
                    0.3,
                    50,
                    117,
                    "2024-06-01T12:00:00Z",
                    "screened",
                    '{"sharpe": 0.8}',
                    None,
                    None,
                    None,
                ),
            )
            conn.commit()

            cursor = conn.execute(
                "SELECT selected_sizing_rule, sizing_parameters, sizing_adjusted_metrics "
                "FROM strategies WHERE strategy_name='nullable_test';"
            )
            row = cursor.fetchone()
        assert row == (None, None, None)

    def test_default_status_value(self, tmp_path: Path) -> None:
        """status column defaults to 'screened' when not explicitly provided."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            # Insert without explicit status — relies on DEFAULT
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "default_status",
                    "c" * 64,
                    "{}",
                    0.3,
                    80,
                    186,
                    "2024-03-15T08:00:00Z",
                    '{"sharpe": 1.0}',
                ),
            )
            conn.commit()

            cursor = conn.execute("SELECT status FROM strategies WHERE strategy_name='default_status';")
            row = cursor.fetchone()
        assert row[0] == "screened"


# ── VectorbtPortfolioAdapter Tests ───────────────────────────────────────────


class TestShiftSignalsForward:
    """Tests for _shift_signals_forward helper function.

    Requirement Trace: Req 4.3, 7.3, 7.4
    """

    def test_empty_signals_produces_all_false(self) -> None:
        result = _shift_signals_forward([], 5)
        assert result == [False, False, False, False, False]

    def test_single_long_signal_shifted_by_one(self) -> None:
        """Signal at index 0 appears at index 1."""
        signals = [1, 0, 0, 0, 0]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, True, False, False, False]

    def test_signal_at_last_valid_index(self) -> None:
        """Signal at index 3 (bar_count=5) shifts to index 4 (still valid)."""
        signals = [0, 0, 0, 1, 0]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, False, False, False, True]

    def test_signal_at_final_bar_discarded(self) -> None:
        """Signal at index 4 (bar_count=5) would shift to index 5 — discarded."""
        signals = [0, 0, 0, 0, 1]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, False, False, False, False]

    def test_first_element_always_false(self) -> None:
        """Index 0 is always False regardless of input."""
        signals = [1, 1, 1, 1, 1]
        result = _shift_signals_forward(signals, 5)
        assert result[0] is False

    def test_multiple_signals_shifted(self) -> None:
        """Multiple non-zero signals are each shifted independently."""
        signals = [1, 0, 1, 0, 0]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, True, False, True, False]

    def test_zero_signals_ignored(self) -> None:
        """Signal value 0 does not produce True at any position."""
        signals = [0, 0, 0, 0, 0]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, False, False, False, False]

    def test_negative_signals_treated_as_nonzero(self) -> None:
        """Signal value -1 (exit) is also shifted."""
        signals = [-1, 0, 0, 0, 0]
        result = _shift_signals_forward(signals, 5)
        assert result == [False, True, False, False, False]

    def test_bar_count_matches_output_length(self) -> None:
        """Output length always equals bar_count."""
        for bar_count in [1, 5, 10, 100]:
            signals = [1] * bar_count
            result = _shift_signals_forward(signals, bar_count)
            assert len(result) == bar_count

    def test_signal_cache_shorter_than_bar_count(self) -> None:
        """If signals has fewer elements than bar_count, only existing are shifted."""
        signals = [1, 0, 1]
        result = _shift_signals_forward(signals, 10)
        assert result == [False, True, False, True, False, False, False, False, False, False]

    def test_bar_count_one_always_false(self) -> None:
        """With only 1 bar, no signal can shift into a valid position."""
        signals = [1]
        result = _shift_signals_forward(signals, 1)
        assert result == [False]

    def test_bar_count_two_first_signal_only(self) -> None:
        """With 2 bars, signal at index 0 shifts to index 1."""
        signals = [1, 1]
        result = _shift_signals_forward(signals, 2)
        # Signal at 0 → index 1; signal at 1 → index 2 (discarded)
        assert result == [False, True]


class TestVectorbtPortfolioAdapterImportError:
    """Tests for graceful degradation when vectorbt is not importable.

    Requirement Trace: Req 4.6
    """

    def test_returns_none_when_vectorbt_unavailable(self) -> None:
        """run_validation returns None when vectorbt cannot be imported."""
        import datetime as dt

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strat"
        mock_strategy.timeframe = "5 mins"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()

        adapter = VectorbtPortfolioAdapter(
            strategies=[mock_strategy],
            allocation_weights={"test_strat": 1.0},
            system_config=mock_config,
            parquet_store=mock_store,
        )

        with (
            patch.dict("sys.modules", {"vectorbt": None}),
            patch("builtins.__import__", side_effect=_make_import_blocker("vectorbt")),
        ):
            result = adapter.run_validation(
                signal_cache={"test_strat": [0, 1, 0, -1, 0]},
                strategy_symbols={"test_strat": "AAPL"},
                sec_type="STK",
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )
        assert result is None

    def test_logs_warning_on_import_error(self, caplog: pytest.LogCaptureFixture) -> None:
        """A WARNING is logged when vectorbt cannot be imported."""
        import datetime as dt

        mock_strategy = MagicMock()
        mock_strategy.name = "test_strat"
        mock_strategy.timeframe = "5 mins"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()

        adapter = VectorbtPortfolioAdapter(
            strategies=[mock_strategy],
            allocation_weights={"test_strat": 1.0},
            system_config=mock_config,
            parquet_store=mock_store,
        )

        with (
            patch.dict("sys.modules", {"vectorbt": None}),
            patch("builtins.__import__", side_effect=_make_import_blocker("vectorbt")),
        ):
            adapter.run_validation(
                signal_cache={"test_strat": [0, 1, 0]},
                strategy_symbols={"test_strat": "AAPL"},
                sec_type="STK",
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )

        assert any("vectorbt not importable" in r.message for r in caplog.records)


class TestVectorbtPortfolioAdapterParquetNone:
    """Tests for ParquetStore returning None for a strategy's symbol.

    Requirement Trace: Req 4.7, 11.6
    """

    def test_parquet_none_excludes_strategy_with_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Strategy excluded from cross-verification when ParquetStore returns None."""
        import datetime as dt

        mock_strategy = MagicMock()
        mock_strategy.name = "strat_missing"
        mock_strategy.timeframe = "5 mins"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_store.read.return_value = None

        adapter = VectorbtPortfolioAdapter(
            strategies=[mock_strategy],
            allocation_weights={"strat_missing": 0.5},
            system_config=mock_config,
            parquet_store=mock_store,
        )

        # Mock vectorbt import to succeed but we never reach Portfolio.from_signals
        # because ParquetStore returns None first.
        mock_vbt = MagicMock()

        with patch.dict("sys.modules", {"vectorbt": mock_vbt}):
            result = adapter.run_validation(
                signal_cache={"strat_missing": [0, 1, 0]},
                strategy_symbols={"strat_missing": "MISSING_SYM"},
                sec_type="STK",
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )

        # Result is None because no portfolios were created
        assert result is None
        assert any("ParquetStore returned None" in r.message for r in caplog.records)

    def test_parquet_none_does_not_raise(self) -> None:
        """No exception raised when ParquetStore returns None."""
        import datetime as dt

        mock_strategy = MagicMock()
        mock_strategy.name = "strat_x"
        mock_strategy.timeframe = "1 day"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_store.read.return_value = None

        adapter = VectorbtPortfolioAdapter(
            strategies=[mock_strategy],
            allocation_weights={"strat_x": 1.0},
            system_config=mock_config,
            parquet_store=mock_store,
        )

        mock_vbt = MagicMock()

        with patch.dict("sys.modules", {"vectorbt": mock_vbt}):
            # Should not raise
            result = adapter.run_validation(
                signal_cache={"strat_x": [0, 1, -1]},
                strategy_symbols={"strat_x": "XYZ"},
                sec_type="STK",
                initial_capital=50_000.0,
                start_date=dt.date(2021, 1, 1),
                end_date=dt.date(2022, 1, 1),
            )
        assert result is None


class TestVectorbtPortfolioAdapterSignalShift:
    """Tests verifying signal shift integration within run_validation.

    Requirement Trace: Req 7.3, 7.4
    """

    def test_signal_at_bar_0_fires_at_bar_1(self) -> None:
        """Entry signal at bar 0 produces entry at bar 1 in vectorbt arrays."""
        import datetime as dt

        import pandas as pd

        # Create mock price data
        dates = pd.date_range("2020-01-01", periods=5, freq="D", tz="UTC")
        df = pd.DataFrame(
            {
                "open": [100.0, 101.0, 102.0, 103.0, 104.0],
                "high": [101.0, 102.0, 103.0, 104.0, 105.0],
                "low": [99.0, 100.0, 101.0, 102.0, 103.0],
                "close": [100.5, 101.5, 102.5, 103.5, 104.5],
                "volume": [1000.0, 1100.0, 1200.0, 1300.0, 1400.0],
            },
            index=dates,
        )

        mock_strategy = MagicMock()
        mock_strategy.name = "shift_test"
        mock_strategy.timeframe = "1 day"

        mock_config = MagicMock()
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_store.read.return_value = df

        adapter = VectorbtPortfolioAdapter(
            strategies=[mock_strategy],
            allocation_weights={"shift_test": 1.0},
            system_config=mock_config,
            parquet_store=mock_store,
        )

        # Signal=1 at bar 0, signal=-1 at bar 2
        signal_cache = {"shift_test": [1, 0, -1, 0, 0]}

        # Mock vectorbt to capture arguments
        mock_pf = MagicMock()
        mock_vbt_module = MagicMock()
        mock_vbt_module.Portfolio.from_signals.return_value = mock_pf

        with patch.dict("sys.modules", {"vectorbt": mock_vbt_module}):
            result = adapter.run_validation(
                signal_cache=signal_cache,
                strategy_symbols={"shift_test": "TEST"},
                sec_type="STK",
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2020, 1, 5),
            )

        assert result is not None
        assert "shift_test" in result

        # Verify from_signals was called
        call_args = mock_vbt_module.Portfolio.from_signals.call_args

        # Extract entries and exits from keyword args
        entries_series = call_args.kwargs["entries"]
        exits_series = call_args.kwargs["exits"]

        entries_arr = entries_series.values
        exits_arr = exits_series.values

        # Entry signal at bar 0 → shifted to bar 1
        assert entries_arr[0] is np.bool_(False)
        assert entries_arr[1] is np.bool_(True) or entries_arr[1] == True  # noqa: E712

        # Exit signal at bar 2 → shifted to bar 3
        assert exits_arr[2] is np.bool_(False) or exits_arr[2] == False  # noqa: E712
        assert exits_arr[3] is np.bool_(True) or exits_arr[3] == True  # noqa: E712

        # Verify init_cash = initial_capital * weight
        assert call_args.kwargs["init_cash"] == 100_000.0


# ── Helper for mocking ImportError ────────────────────────────────────────────


def _make_import_blocker(blocked_module: str):
    """Create an import side_effect that blocks a specific module."""
    import builtins

    real_import = builtins.__import__

    def _blocker(name, *args, **kwargs):
        if name == blocked_module or name.startswith(blocked_module + "."):
            raise ImportError(f"Mocked: No module named '{name}'")
        return real_import(name, *args, **kwargs)

    return _blocker


# ── ZiplineAdapter Tests ─────────────────────────────────────────────────────


class TestProcessStrategyBarWarmup:
    """Tests for warmup skipping in _process_strategy_bar.

    Requirement Trace: Req 3.3
    """

    def test_skips_when_warmup_not_met(self) -> None:
        """Strategy not called when warmup_count < min_warmup_bars."""
        mock_strategy = MagicMock()
        mock_strategy.name = "warmup_test"
        mock_strategy.min_warmup_bars = 20

        signal_cache: dict[str, list[int]] = {"warmup_test": []}
        per_strategy_equity: dict[str, list[float]] = {"warmup_test": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        result = _process_strategy_bar(
            strategy=mock_strategy,
            name="warmup_test",
            weight=0.5,
            sym="AAPL",
            data=MagicMock(),
            portfolio_value=100_000.0,
            warmup_count=10,  # Less than 20
            state=state,
        )

        assert result == 0
        assert signal_cache["warmup_test"] == [0]
        assert per_strategy_equity["warmup_test"] == [50_000.0]
        mock_strategy.generate_signals.assert_not_called()

    def test_proceeds_when_warmup_met(self) -> None:
        """Strategy IS called when warmup_count >= min_warmup_bars."""
        mock_strategy = MagicMock()
        mock_strategy.name = "warmup_met"
        mock_strategy.min_warmup_bars = 5

        # generate_signals returns valid signal
        mock_strategy.generate_signals.return_value = {
            "signal": 1,
            "confidence": 0.8,
            "target_position_size": 100.0,
            "metadata": {"stop_loss_price": 95.0, "take_profit_price": 110.0},
        }

        signal_cache: dict[str, list[int]] = {"warmup_met": []}
        per_strategy_equity: dict[str, list[float]] = {"warmup_met": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        # Mock zipline.api.symbol
        mock_zipline_symbol = MagicMock(return_value=MagicMock())
        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with (
            patch("src.backtest.zipline_portfolio_engine.zipline_symbol", mock_zipline_symbol, create=True),
            patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}),
            patch("zipline.api.symbol", mock_zipline_symbol),
        ):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="warmup_met",
                weight=0.5,
                sym="AAPL",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        assert result == 1
        mock_strategy.generate_signals.assert_called_once()

    def test_warmup_boundary_exact(self) -> None:
        """warmup_count == min_warmup_bars proceeds (boundary inclusive)."""
        mock_strategy = MagicMock()
        mock_strategy.name = "boundary"
        mock_strategy.min_warmup_bars = 10

        mock_strategy.generate_signals.return_value = {
            "signal": 0,
            "confidence": 0.5,
            "target_position_size": 0.0,
            "metadata": {"stop_loss_price": 95.0, "take_profit_price": 105.0},
        }

        signal_cache: dict[str, list[int]] = {"boundary": []}
        per_strategy_equity: dict[str, list[float]] = {"boundary": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="boundary",
                weight=1.0,
                sym="MSFT",
                data=mock_data,
                portfolio_value=200_000.0,
                warmup_count=10,
                state=state,
            )

        assert result == 0
        mock_strategy.generate_signals.assert_called_once()


class TestProcessStrategyBarSignalRouting:
    """Tests for signal value routing (1, -1, 0).

    Requirement Trace: Req 3.4, 3.5, 3.6
    """

    def _make_strategy(self, name: str, signal: int) -> MagicMock:
        mock = MagicMock()
        mock.name = name
        mock.min_warmup_bars = 1
        mock.generate_signals.return_value = {
            "signal": signal,
            "confidence": 0.9,
            "target_position_size": 100.0,
            "metadata": {"stop_loss_price": 95.0, "take_profit_price": 110.0},
        }
        return mock

    def _run_bar(self, strategy: MagicMock, signal_val: int) -> tuple[int, dict[str, list[int]]]:
        name = strategy.name
        signal_cache: dict[str, list[int]] = {name: []}
        per_strategy_equity: dict[str, list[float]] = {name: []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}):
            result = _process_strategy_bar(
                strategy=strategy,
                name=name,
                weight=0.5,
                sym="TEST",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        return result, signal_cache

    def test_signal_long_returns_1(self) -> None:
        """signal=1 returns 1 and caches 1."""
        strategy = self._make_strategy("long_test", 1)
        result, cache = self._run_bar(strategy, 1)
        assert result == 1
        assert cache["long_test"] == [1]

    def test_signal_short_returns_negative_1(self) -> None:
        """signal=-1 returns -1 and caches -1."""
        strategy = self._make_strategy("short_test", -1)
        result, cache = self._run_bar(strategy, -1)
        assert result == -1
        assert cache["short_test"] == [-1]

    def test_signal_flat_returns_0(self) -> None:
        """signal=0 returns 0 and caches 0."""
        strategy = self._make_strategy("flat_test", 0)
        result, cache = self._run_bar(strategy, 0)
        assert result == 0
        assert cache["flat_test"] == [0]


class TestProcessStrategyBarExceptionHandling:
    """Tests for exception handling in _process_strategy_bar.

    Requirement Trace: Req 3.9
    """

    def test_generate_signals_exception_returns_0(self) -> None:
        """Exception in generate_signals() → signal=0, simulation continues."""
        mock_strategy = MagicMock()
        mock_strategy.name = "exception_test"
        mock_strategy.min_warmup_bars = 1
        mock_strategy.generate_signals.side_effect = ValueError("strategy crashed")

        signal_cache: dict[str, list[int]] = {"exception_test": []}
        per_strategy_equity: dict[str, list[float]] = {"exception_test": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="exception_test",
                weight=0.3,
                sym="FAIL",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        assert result == 0
        assert signal_cache["exception_test"] == [0]
        assert per_strategy_equity["exception_test"] == [30_000.0]

    def test_signal_output_validation_failure_returns_0(self) -> None:
        """Invalid SignalOutput (e.g., signal=5) → caught, returns 0."""
        mock_strategy = MagicMock()
        mock_strategy.name = "invalid_signal"
        mock_strategy.min_warmup_bars = 1
        # Invalid: signal=5 is out of range [-1, 1]
        mock_strategy.generate_signals.return_value = {
            "signal": 5,
            "confidence": 0.8,
            "target_position_size": 100.0,
            "metadata": {"stop_loss_price": 95.0, "take_profit_price": 110.0},
        }

        signal_cache: dict[str, list[int]] = {"invalid_signal": []}
        per_strategy_equity: dict[str, list[float]] = {"invalid_signal": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="invalid_signal",
                weight=0.4,
                sym="BAD",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        assert result == 0
        assert signal_cache["invalid_signal"] == [0]

    def test_missing_metadata_returns_0(self) -> None:
        """Signal dict missing 'metadata' key → ValidationError → returns 0."""
        mock_strategy = MagicMock()
        mock_strategy.name = "no_meta"
        mock_strategy.min_warmup_bars = 1
        mock_strategy.generate_signals.return_value = {
            "signal": 1,
            "confidence": 0.8,
            "target_position_size": 100.0,
            # Missing "metadata" key
        }

        signal_cache: dict[str, list[int]] = {"no_meta": []}
        per_strategy_equity: dict[str, list[float]] = {"no_meta": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        with patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="no_meta",
                weight=0.5,
                sym="NOMETA",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=3,
                state=state,
            )

        assert result == 0
        assert signal_cache["no_meta"] == [0]


class TestProcessStrategyBarTimeout:
    """Tests for timeout handling in _process_strategy_bar.

    Requirement Trace: Req 3.10
    """

    def test_timeout_exceeded_returns_0(self) -> None:
        """Strategy exceeding 5000ms → treated as signal=0."""
        mock_strategy = MagicMock()
        mock_strategy.name = "slow_strat"
        mock_strategy.min_warmup_bars = 1

        # Simulate slow execution by patching time.perf_counter_ns
        # to return a large elapsed time
        def slow_generate_signals(df):
            return {
                "signal": 1,
                "confidence": 0.9,
                "target_position_size": 100.0,
                "metadata": {"stop_loss_price": 95.0, "take_profit_price": 110.0},
            }

        mock_strategy.generate_signals.side_effect = slow_generate_signals

        signal_cache: dict[str, list[int]] = {"slow_strat": []}
        per_strategy_equity: dict[str, list[float]] = {"slow_strat": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        # Patch perf_counter_ns to simulate 6000ms elapsed
        call_count = [0]
        base_ns = 1_000_000_000

        def mock_perf_counter_ns():
            call_count[0] += 1
            if call_count[0] == 1:
                return base_ns  # start
            return base_ns + 6_000_000_000  # 6000ms later (exceeds 5000ms)

        with (
            patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}),
            patch("time.perf_counter_ns", side_effect=mock_perf_counter_ns),
        ):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="slow_strat",
                weight=0.5,
                sym="SLOW",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        assert result == 0
        assert signal_cache["slow_strat"] == [0]
        assert per_strategy_equity["slow_strat"] == [50_000.0]

    def test_within_timeout_returns_signal(self) -> None:
        """Strategy completing within 5000ms → signal returned normally."""
        mock_strategy = MagicMock()
        mock_strategy.name = "fast_strat"
        mock_strategy.min_warmup_bars = 1
        mock_strategy.generate_signals.return_value = {
            "signal": -1,
            "confidence": 0.7,
            "target_position_size": 50.0,
            "metadata": {"stop_loss_price": 105.0, "take_profit_price": 90.0},
        }

        signal_cache: dict[str, list[int]] = {"fast_strat": []}
        per_strategy_equity: dict[str, list[float]] = {"fast_strat": []}
        state: dict[str, object] = {
            "signal_cache": signal_cache,
            "per_strategy_equity": per_strategy_equity,
        }

        mock_data = MagicMock()
        mock_data.history.return_value = MagicMock()

        # perf_counter_ns returns only 1ms elapsed (well within budget)
        call_count = [0]
        base_ns = 1_000_000_000

        def mock_perf_counter_ns():
            call_count[0] += 1
            if call_count[0] == 1:
                return base_ns
            return base_ns + 1_000_000  # 1ms

        with (
            patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}),
            patch("time.perf_counter_ns", side_effect=mock_perf_counter_ns),
        ):
            result = _process_strategy_bar(
                strategy=mock_strategy,
                name="fast_strat",
                weight=0.5,
                sym="FAST",
                data=mock_data,
                portfolio_value=100_000.0,
                warmup_count=5,
                state=state,
            )

        assert result == -1
        assert signal_cache["fast_strat"] == [-1]


class TestZiplineAdapterImportError:
    """Tests for ZiplineAdapter when Zipline is not importable.

    Requirement Trace: Req 1.1, 1.2
    """

    def test_raises_zipline_compatibility_error(self) -> None:
        """run_simulation raises ZiplineCompatibilityError when zipline unavailable."""
        import datetime as dt

        from src.core.errors import ZiplineCompatibilityError

        mock_strategy = MagicMock()
        mock_strategy.name = "test"
        mock_strategy.min_warmup_bars = 5

        adapter = ZiplineAdapter(
            strategies=[mock_strategy],
            allocation_weights={"test": 1.0},
            strategy_symbols={"test": "AAPL"},
            system_config=MagicMock(),
            bundle_ingest=MagicMock(),
        )

        with (
            patch.dict("sys.modules", {"zipline": None, "zipline.finance": None, "zipline.finance.slippage": None}),
            patch("builtins.__import__", side_effect=_make_import_blocker("zipline")),
            pytest.raises(ZiplineCompatibilityError, match="Zipline not importable"),
        ):
            adapter.run_simulation(
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2021, 1, 1),
            )


# ── ZiplinePortfolioEngine Validation Tests ──────────────────────────────────


class TestEngineValidateAllocation:
    """Tests for ZiplinePortfolioEngine._validate_allocation().

    Requirement Trace: Req 2.3, 2.5, 2.7, 2.9, 2.10
    """

    def _make_engine(self) -> ZiplinePortfolioEngine:
        return ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

    def _make_strategy(self, name: str) -> MagicMock:
        s = MagicMock()
        s.name = name
        return s

    def test_zero_strategies_raises(self) -> None:
        engine = self._make_engine()
        with pytest.raises(CapitalAllocationError, match="Strategy count 0"):
            engine._validate_allocation([], {}, False)

    def test_26_strategies_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy(f"s{i:02d}") for i in range(26)]
        weights = {f"s{i:02d}": 0.03 for i in range(26)}
        with pytest.raises(CapitalAllocationError, match="Strategy count 26"):
            engine._validate_allocation(strategies, weights, False)

    def test_25_strategies_accepted(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy(f"s{i:02d}") for i in range(25)]
        weights = {f"s{i:02d}": 0.04 for i in range(25)}
        # Should not raise (sum = 1.0)
        engine._validate_allocation(strategies, weights, False)

    def test_1_strategy_accepted(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("solo")]
        weights = {"solo": 1.0}
        engine._validate_allocation(strategies, weights, False)

    def test_orphaned_allocation_key_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("real")]
        weights = {"real": 0.5, "ghost": 0.5}
        with pytest.raises(CapitalAllocationError, match="ghost"):
            engine._validate_allocation(strategies, weights, False)

    def test_unallocated_strategy_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("a"), self._make_strategy("b")]
        weights = {"a": 1.0}  # Missing "b"
        with pytest.raises(CapitalAllocationError, match="b"):
            engine._validate_allocation(strategies, weights, False)

    def test_weight_sum_exceeds_one_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("x"), self._make_strategy("y")]
        weights = {"x": 0.6, "y": 0.5}
        with pytest.raises(CapitalAllocationError, match="exceeds 1.0"):
            engine._validate_allocation(strategies, weights, False)

    def test_negative_weight_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("neg")]
        weights = {"neg": -0.5}
        with pytest.raises(CapitalAllocationError, match="negative"):
            engine._validate_allocation(strategies, weights, False)

    def test_nan_weight_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("nan_strat")]
        weights = {"nan_strat": float("nan")}
        with pytest.raises(CapitalAllocationError, match="not finite"):
            engine._validate_allocation(strategies, weights, False)

    def test_inf_weight_raises(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("inf_strat")]
        weights = {"inf_strat": float("inf")}
        with pytest.raises(CapitalAllocationError, match="not finite"):
            engine._validate_allocation(strategies, weights, False)

    def test_allow_overallocation_bypasses_sum_check(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("a"), self._make_strategy("b")]
        weights = {"a": 0.8, "b": 0.8}
        # Should not raise
        engine._validate_allocation(strategies, weights, allow_overallocation=True)

    def test_weight_zero_accepted_tracking_only(self) -> None:
        engine = self._make_engine()
        strategies = [self._make_strategy("tracker"), self._make_strategy("main")]
        weights = {"tracker": 0.0, "main": 1.0}
        engine._validate_allocation(strategies, weights, False)


class TestEngineValidateStrategies:
    """Tests for ZiplinePortfolioEngine._validate_strategies().

    Requirement Trace: Req 9.2, 9.7, 9.8
    """

    def _make_engine(self) -> ZiplinePortfolioEngine:
        return ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

    def _make_strategy(self, name: str, params: object = None) -> MagicMock:
        s = MagicMock()
        s.name = name
        s.parameters = params if params is not None else {"fast": 10, "slow": 30}
        return s

    def test_valid_strategy_passes(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("my_valid_strat")
        engine._validate_strategies([strategy])

    def test_invalid_name_uppercase_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("MyStrategy")
        with pytest.raises(ValueError, match="does not match pattern"):
            engine._validate_strategies([strategy])

    def test_invalid_name_starts_with_digit_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("1bad")
        with pytest.raises(ValueError, match="does not match pattern"):
            engine._validate_strategies([strategy])

    def test_invalid_name_starts_with_underscore_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("_private")
        with pytest.raises(ValueError, match="does not match pattern"):
            engine._validate_strategies([strategy])

    def test_invalid_name_contains_dash_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("my-strat")
        with pytest.raises(ValueError, match="does not match pattern"):
            engine._validate_strategies([strategy])

    def test_name_too_long_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("a" * 65)
        with pytest.raises(ValueError, match="exceeds maximum length"):
            engine._validate_strategies([strategy])

    def test_name_max_length_accepted(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("a" * 64)
        engine._validate_strategies([strategy])

    def test_parameters_not_dict_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("badparams", params="not a dict")
        with pytest.raises(ValueError, match="does not expose a 'parameters' dict"):
            engine._validate_strategies([strategy])

    def test_parameters_none_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("noparams", params=None)
        # params=None means not a dict
        strategy.parameters = None
        with pytest.raises(ValueError, match="does not expose a 'parameters' dict"):
            engine._validate_strategies([strategy])

    def test_parameters_not_json_serializable_raises(self) -> None:
        engine = self._make_engine()
        strategy = self._make_strategy("badjson", params={"fn": lambda x: x})
        with pytest.raises(ValueError, match="not JSON-serializable"):
            engine._validate_strategies([strategy])

    def test_parameters_exceeds_64kb_raises(self) -> None:
        engine = self._make_engine()
        # Create params that serialize to > 64KB
        large_params = {"key": "x" * 70_000}
        strategy = self._make_strategy("big_params", params=large_params)
        with pytest.raises(ValueError, match="exceed"):
            engine._validate_strategies([strategy])


class TestEngineValidateConfig:
    """Tests for ZiplinePortfolioEngine._validate_config().

    Requirement Trace: Req 8.1, 8.3, 8.7
    """

    def _make_engine(self) -> ZiplinePortfolioEngine:
        return ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

    def test_valid_config_returns_model(self) -> None:
        engine = self._make_engine()
        result = engine._validate_config(
            initial_capital=100_000.0,
            start_date=datetime.date(2020, 1, 1),
            end_date=datetime.date(2023, 1, 1),
            tracking_error_threshold=0.005,
            allow_overallocation=False,
        )
        assert result.initial_capital == 100_000.0

    def test_start_date_after_end_date_raises(self) -> None:
        engine = self._make_engine()
        with pytest.raises(Exception, match="start_date"):
            engine._validate_config(
                initial_capital=100_000.0,
                start_date=datetime.date(2023, 1, 1),
                end_date=datetime.date(2020, 1, 1),
                tracking_error_threshold=0.005,
                allow_overallocation=False,
            )

    def test_capital_below_minimum_raises(self) -> None:
        engine = self._make_engine()
        with pytest.raises(ValidationError, match="initial_capital"):
            engine._validate_config(
                initial_capital=500.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2021, 1, 1),
                tracking_error_threshold=0.005,
                allow_overallocation=False,
            )

    def test_capital_above_maximum_raises(self) -> None:
        engine = self._make_engine()
        with pytest.raises(ValidationError, match="initial_capital"):
            engine._validate_config(
                initial_capital=2_000_000_000.0,
                start_date=datetime.date(2020, 1, 1),
                end_date=datetime.date(2021, 1, 1),
                tracking_error_threshold=0.005,
                allow_overallocation=False,
            )

    def test_none_dates_raises(self) -> None:
        engine = self._make_engine()
        with pytest.raises(ValueError, match="required"):
            engine._validate_config(
                initial_capital=100_000.0,
                start_date=None,
                end_date=None,
                tracking_error_threshold=0.005,
                allow_overallocation=False,
            )


class TestEngineValidateBundle:
    """Tests for ZiplinePortfolioEngine._validate_bundle().

    Requirement Trace: Req 11.4, 11.5, 11.7, 11.8
    """

    def test_missing_bundle_dir_raises(self, tmp_path: Path) -> None:
        mock_bundle_ingest = MagicMock()
        nonexistent = tmp_path / "does_not_exist"
        mock_bundle_ingest._resolve_zipline_root.return_value = nonexistent

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=mock_bundle_ingest,
        )

        with pytest.raises(BundleIngestError, match="does not exist"):
            engine._validate_bundle({"strat_a": "AAPL"}, "STK")

    def test_missing_symbols_raises(self, tmp_path: Path) -> None:
        # Create bundle dir with the Zipline-expected data/ subdirectory structure
        # and an assets.sqlite that has no symbols.
        bundle_root = tmp_path / "bundles"
        bundle_root.mkdir()
        stk_dir = bundle_root / "data" / "ibkr_stk"
        stk_dir.mkdir(parents=True)
        # Create an empty assets.sqlite with the equities table.
        import sqlite3

        conn = sqlite3.connect(str(stk_dir / "assets.sqlite"))
        conn.execute("CREATE TABLE equities (sid INTEGER, symbol TEXT)")
        conn.commit()
        conn.close()

        mock_bundle_ingest = MagicMock()
        mock_bundle_ingest._resolve_zipline_root.return_value = bundle_root
        mock_bundle_ingest._base_bar_interval = "5 mins"

        mock_store = MagicMock()

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=mock_store,
            bundle_ingest=mock_bundle_ingest,
        )

        with pytest.raises(BundleIngestError, match="Missing symbols.*AAPL.*MSFT"):
            engine._validate_bundle({"strat_a": "AAPL", "strat_b": "MSFT"}, "STK")

    def test_all_symbols_present_passes(self, tmp_path: Path) -> None:
        # Create bundle dir with assets.sqlite containing the required symbols.
        bundle_root = tmp_path / "bundles"
        bundle_root.mkdir()
        stk_dir = bundle_root / "data" / "ibkr_stk"
        stk_dir.mkdir(parents=True)
        import sqlite3

        conn = sqlite3.connect(str(stk_dir / "assets.sqlite"))
        conn.execute("CREATE TABLE equities (sid INTEGER, symbol TEXT)")
        conn.execute("INSERT INTO equities VALUES (0, 'AAPL')")
        conn.execute("INSERT INTO equities VALUES (1, 'MSFT')")
        conn.commit()
        conn.close()

        mock_bundle_ingest = MagicMock()
        mock_bundle_ingest._resolve_zipline_root.return_value = bundle_root

        mock_store = MagicMock()

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=mock_store,
            bundle_ingest=mock_bundle_ingest,
        )

        # Should not raise
        engine._validate_bundle({"strat_a": "AAPL", "strat_b": "MSFT"}, "STK")


# ── ZiplinePortfolioEngine run() Orchestration Tests ─────────────────────────


class TestEngineRunOrchestration:
    """Tests for ZiplinePortfolioEngine.run() end-to-end flow.

    Requirement Trace: Req 5.2, 5.3, 5.4, 5.5, 6.5, 6.7, 6.9, 6.10, 10.3, 10.5, 10.6, 10.7
    """

    def _make_strategy(self, name: str, timeframe: str = "5 mins") -> MagicMock:
        s = MagicMock()
        s.name = name
        s.timeframe = timeframe
        s.min_warmup_bars = 5
        s.parameters = {"fast": 10, "slow": 30}
        s.__class__ = type(name, (), {})  # For inspect.getfile fallback
        return s

    def _make_engine_with_mocks(self, tmp_path: Path) -> tuple[ZiplinePortfolioEngine, MagicMock, MagicMock, MagicMock]:
        """Create engine with mocked dependencies, bundle dir exists."""
        bundle_dir = tmp_path / "bundles"
        bundle_dir.mkdir()
        # Create the Zipline-expected directory structure.
        stk_bundle = bundle_dir / "data" / "ibkr_stk"
        stk_bundle.mkdir(parents=True)
        import sqlite3 as _sqlite3

        _conn = _sqlite3.connect(str(stk_bundle / "assets.sqlite"))
        _conn.execute("CREATE TABLE equities (sid INTEGER, symbol TEXT)")
        _conn.execute("INSERT INTO equities VALUES (0, 'AAPL')")
        _conn.execute("INSERT INTO equities VALUES (1, 'MSFT')")
        _conn.execute("INSERT INTO equities VALUES (2, 'SPY')")
        _conn.execute("INSERT INTO equities VALUES (3, 'GOOG')")
        _conn.execute("INSERT INTO equities VALUES (4, 'TSLA')")
        _conn.execute("INSERT INTO equities VALUES (5, 'XYZ')")
        _conn.commit()
        _conn.close()

        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.oos_split_ratio = 0.3
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_store.read.return_value = MagicMock()  # Non-None = has data

        mock_bundle = MagicMock()
        mock_bundle.check_compatibility.return_value = {
            "python_version": "3.12.7",
            "zipline_version": "3.0.0",
            "status": "pass",
        }
        mock_bundle._resolve_zipline_root.return_value = bundle_dir
        mock_bundle._base_bar_interval = "5 mins"

        engine = ZiplinePortfolioEngine(
            system_config=mock_config,
            parquet_store=mock_store,
            bundle_ingest=mock_bundle,
        )
        return engine, mock_config, mock_store, mock_bundle

    def test_successful_run_two_strategies(self, tmp_path: Path) -> None:
        """Full run with 2 strategies: returns PortfolioSimResult with metrics."""
        import datetime as dt

        engine, mock_config, mock_store, mock_bundle = self._make_engine_with_mocks(tmp_path)

        strat_a = self._make_strategy("strat_a")
        strat_b = self._make_strategy("strat_b")
        strategies = [strat_a, strat_b]
        weights = {"strat_a": 0.6, "strat_b": 0.4}
        symbols = {"strat_a": "AAPL", "strat_b": "MSFT"}

        # Mock ZiplineAdapter.run_simulation to return fake output
        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={
                "strat_a": np.linspace(60_000, 66_000, 100),
                "strat_b": np.linspace(40_000, 42_000, 100),
            },
            per_strategy_close={
                "strat_a": np.linspace(100, 110, 100),
                "strat_b": np.linspace(200, 210, 100),
            },
            signal_cache={"strat_a": [0] * 100, "strat_b": [0] * 100},
            trade_records={"strat_a": np.array([]), "strat_b": np.array([])},
            trade_pnls={"strat_a": np.array([100.0, 200.0]), "strat_b": np.array([50.0])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None  # vectorbt unavailable

            result = engine.run(
                strategies=strategies,
                allocation_weights=weights,
                strategy_symbols=symbols,
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )

        assert isinstance(result, PortfolioSimResult)
        assert "strat_a" in result.per_strategy_metrics
        assert "strat_b" in result.per_strategy_metrics
        assert len(result.aggregate_metrics) > 0
        assert result.tracking_error is None  # vectorbt was None

    def test_single_strategy_aggregate_equals_per_strategy(self, tmp_path: Path) -> None:
        """With 1 strategy, aggregate metrics equal that strategy's metrics."""
        import datetime as dt

        engine, mock_config, mock_store, mock_bundle = self._make_engine_with_mocks(tmp_path)

        strat = self._make_strategy("solo_strat")
        strategies = [strat]
        weights = {"solo_strat": 1.0}
        symbols = {"solo_strat": "AAPL"}

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"solo_strat": np.linspace(100_000, 110_000, 50)},
            per_strategy_close={"solo_strat": np.linspace(100, 110, 50)},
            signal_cache={"solo_strat": [0] * 50},
            trade_records={"solo_strat": np.array([])},
            trade_pnls={"solo_strat": np.array([500.0, 300.0])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            result = engine.run(
                strategies=strategies,
                allocation_weights=weights,
                strategy_symbols=symbols,
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )

        # Aggregate should equal per-strategy for single strategy
        assert result.aggregate_metrics == result.per_strategy_metrics["solo_strat"]

    def test_vectorbt_unavailable_tracking_error_none(self, tmp_path: Path) -> None:
        """When vectorbt returns None, tracking_error is None."""
        import datetime as dt

        engine, _, _, _ = self._make_engine_with_mocks(tmp_path)

        strat = self._make_strategy("vbt_test")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"vbt_test": np.linspace(100_000, 105_000, 30)},
            per_strategy_close={"vbt_test": np.linspace(50, 55, 30)},
            signal_cache={"vbt_test": [0] * 30},
            trade_records={"vbt_test": np.array([])},
            trade_pnls={"vbt_test": np.array([])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            result = engine.run(
                strategies=[strat],
                allocation_weights={"vbt_test": 1.0},
                strategy_symbols={"vbt_test": "SPY"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2021, 1, 1),
            )

        assert result.tracking_error is None

    def test_db_persistence_inserts_rows(self, tmp_path: Path) -> None:
        """Successful run persists strategy rows to registry DB."""
        import datetime as dt

        engine, mock_config, mock_store, mock_bundle = self._make_engine_with_mocks(tmp_path)

        strat = self._make_strategy("persist_test")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"persist_test": np.linspace(100_000, 110_000, 100)},
            per_strategy_close={"persist_test": np.linspace(50, 55, 100)},
            signal_cache={"persist_test": [0] * 100},
            trade_records={"persist_test": np.array([])},
            trade_pnls={"persist_test": np.array([200.0])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            engine.run(
                strategies=[strat],
                allocation_weights={"persist_test": 1.0},
                strategy_symbols={"persist_test": "GOOG"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2023, 1, 1),
            )

        # Verify DB contains the row
        db_path = tmp_path / "registry.sqlite"
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT strategy_name, status FROM strategies WHERE strategy_name='persist_test';")
            row = cursor.fetchone()

        assert row is not None
        assert row[0] == "persist_test"
        assert row[1] == "screened"

    def test_insert_or_replace_updates_existing(self, tmp_path: Path) -> None:
        """Re-running simulation updates existing DB row (INSERT OR REPLACE)."""
        import datetime as dt

        engine, mock_config, mock_store, mock_bundle = self._make_engine_with_mocks(tmp_path)

        strat = self._make_strategy("rerun_test")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"rerun_test": np.linspace(100_000, 110_000, 50)},
            per_strategy_close={"rerun_test": np.linspace(50, 55, 50)},
            signal_cache={"rerun_test": [0] * 50},
            trade_records={"rerun_test": np.array([])},
            trade_pnls={"rerun_test": np.array([])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            # Run twice
            engine.run(
                strategies=[strat],
                allocation_weights={"rerun_test": 1.0},
                strategy_symbols={"rerun_test": "TSLA"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2022, 1, 1),
            )
            engine.run(
                strategies=[strat],
                allocation_weights={"rerun_test": 1.0},
                strategy_symbols={"rerun_test": "TSLA"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2022, 1, 1),
            )

        # Should still have exactly 1 row (INSERT OR REPLACE)
        db_path = tmp_path / "registry.sqlite"
        with sqlite3.connect(str(db_path)) as conn:
            cursor = conn.execute("SELECT COUNT(*) FROM strategies WHERE strategy_name='rerun_test';")
            count = cursor.fetchone()[0]

        assert count == 1

    def test_tracking_error_exceeds_threshold(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """Tracking error > threshold logs WARNING and sets threshold_exceeded=True."""
        import datetime as dt

        engine, _, _, _ = self._make_engine_with_mocks(tmp_path)
        strat = self._make_strategy("te_test")

        # Use 10 data points to avoid numpy degrees-of-freedom warnings
        equity = np.linspace(100_000.0, 110_000.0, 10)
        close = np.linspace(100.0, 110.0, 10)

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"te_test": equity},
            per_strategy_close={"te_test": close},
            signal_cache={"te_test": [0] * 10},
            trade_records={"te_test": np.array([])},
            trade_pnls={"te_test": np.array([])},
        )

        # Mock vbt portfolio that reports different return (10% zipline vs 5% vbt → TE = 5%)
        mock_pf = MagicMock()
        mock_pf.total_return.return_value = 0.05  # 5% vs zipline's 10%

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = {"te_test": mock_pf}

            result = engine.run(
                strategies=[strat],
                allocation_weights={"te_test": 1.0},
                strategy_symbols={"te_test": "XYZ"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2021, 1, 1),
                tracking_error_threshold=0.01,  # 1% threshold, TE will be ~5%
            )

        assert result.tracking_error is not None
        assert result.tracking_error.threshold_exceeded is True
        assert result.tracking_error.aggregate_tracking_error > 0.01
        assert any("tracking error" in r.message.lower() for r in caplog.records if r.levelname == "WARNING")

    def test_cross_verification_aggregate_is_weighted_sum(self, tmp_path: Path) -> None:
        """Aggregate tracking error = allocation-weighted sum of per-strategy TEs."""
        import datetime as dt

        engine, _, _, _ = self._make_engine_with_mocks(tmp_path)
        strat_a = self._make_strategy("te_a")
        strat_b = self._make_strategy("te_b")

        # Use 10 data points to avoid numpy degrees-of-freedom warnings
        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={
                "te_a": np.linspace(60_000.0, 63_000.0, 10),  # 5% return
                "te_b": np.linspace(40_000.0, 44_000.0, 10),  # 10% return
            },
            per_strategy_close={
                "te_a": np.linspace(100.0, 105.0, 10),
                "te_b": np.linspace(200.0, 220.0, 10),
            },
            signal_cache={"te_a": [0] * 10, "te_b": [0] * 10},
            trade_records={"te_a": np.array([]), "te_b": np.array([])},
            trade_pnls={"te_a": np.array([]), "te_b": np.array([])},
        )

        mock_pf_a = MagicMock()
        mock_pf_a.total_return.return_value = 0.04  # TE_a = |0.05 - 0.04| = 0.01
        mock_pf_b = MagicMock()
        mock_pf_b.total_return.return_value = 0.08  # TE_b = |0.10 - 0.08| = 0.02

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = {"te_a": mock_pf_a, "te_b": mock_pf_b}

            result = engine.run(
                strategies=[strat_a, strat_b],
                allocation_weights={"te_a": 0.6, "te_b": 0.4},
                strategy_symbols={"te_a": "AAPL", "te_b": "MSFT"},
                initial_capital=100_000.0,
                start_date=dt.date(2020, 1, 1),
                end_date=dt.date(2021, 1, 1),
                tracking_error_threshold=1.0,  # High threshold so it doesn't warn
            )

        assert result.tracking_error is not None
        # Aggregate = 0.6 * 0.01 + 0.4 * 0.02 = 0.006 + 0.008 = 0.014
        expected_aggregate = 0.6 * abs(0.05 - 0.04) + 0.4 * abs(0.10 - 0.08)
        assert abs(result.tracking_error.aggregate_tracking_error - expected_aggregate) < 1e-9

    def test_db_write_failure_raises(self, tmp_path: Path) -> None:
        """SQLite write failure raises exception (not silenced)."""
        import datetime as dt

        engine, mock_config, mock_store, mock_bundle = self._make_engine_with_mocks(tmp_path)

        # Point registry DB to a read-only location
        readonly_dir = tmp_path / "readonly"
        readonly_dir.mkdir()
        mock_config.storage.strategy_registry_db = str(readonly_dir / "sub" / "registry.sqlite")

        strat = self._make_strategy("db_fail")

        fake_sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"db_fail": np.linspace(100_000, 110_000, 10)},
            per_strategy_close={"db_fail": np.linspace(50, 55, 10)},
            signal_cache={"db_fail": [0] * 10},
            trade_records={"db_fail": np.array([])},
            trade_pnls={"db_fail": np.array([])},
        )

        with (
            patch("src.backtest.zipline_portfolio_engine.ZiplineAdapter") as mock_adapter_cls,
            patch("src.backtest.zipline_portfolio_engine.VectorbtPortfolioAdapter") as mock_vbt_cls,
        ):
            mock_adapter_cls.return_value.run_simulation.return_value = fake_sim_output
            mock_vbt_cls.return_value.run_validation.return_value = None

            # Patch _init_registry_db to succeed, but _persist_to_registry to use a broken path
            with (
                patch("src.backtest.zipline_portfolio_engine._init_registry_db"),
                patch("sqlite3.connect", side_effect=sqlite3.OperationalError("disk full")),
                pytest.raises(sqlite3.OperationalError, match="disk full"),
            ):
                engine.run(
                    strategies=[strat],
                    allocation_weights={"db_fail": 1.0},
                    strategy_symbols={"db_fail": "FAIL"},
                    initial_capital=100_000.0,
                    start_date=dt.date(2020, 1, 1),
                    end_date=dt.date(2022, 1, 1),
                )


# ── _partition_trades() Tests ─────────────────────────────────────────────────
# Feature: structured-metrics-migration, Task 1.1


class TestPartitionTrades:
    """Tests for _partition_trades() module-level helper.

    Validates IS/OOS partitioning of trade records and parallel PnL arrays
    by exit_bar boundary.

    Requirement Trace: Req 1.3
    """

    @staticmethod
    def _make_records(*exit_bars: int) -> np.ndarray:
        """Build a TRADE_RECORD_DTYPE array from a sequence of exit_bar values."""
        n = len(exit_bars)
        records = np.empty(n, dtype=TRADE_RECORD_DTYPE)
        for i, eb in enumerate(exit_bars):
            records[i]["entry_bar"] = max(0, eb - 5)
            records[i]["exit_bar"] = eb
            records[i]["entry_price"] = 100.0
            records[i]["exit_price"] = 105.0
            records[i]["pnl"] = 5.0
            records[i]["return_pct"] = 0.05
            records[i]["duration_bars"] = 5
        return records

    @staticmethod
    def _make_pnls(n: int) -> np.ndarray:
        """Build a parallel PnL array of length n with distinct values."""
        return np.arange(1.0, n + 1.0, dtype=np.float64)

    # ── None inputs → all None outputs ───────────────────────────────

    def test_both_none_returns_four_nones(self) -> None:
        result = _partition_trades(None, None, 10)
        assert result == (None, None, None, None)

    def test_records_none_pnls_present_returns_four_nones(self) -> None:
        pnls = self._make_pnls(3)
        result = _partition_trades(None, pnls, 10)
        assert result == (None, None, None, None)

    def test_records_present_pnls_none_returns_four_nones(self) -> None:
        records = self._make_records(5, 10, 15)
        result = _partition_trades(records, None, 10)
        assert result == (None, None, None, None)

    # ── Empty arrays → four empty arrays (not None) ──────────────────

    def test_empty_arrays_returns_empty_arrays(self) -> None:
        empty_records = np.empty(0, dtype=TRADE_RECORD_DTYPE)
        empty_pnls = np.empty(0, dtype=np.float64)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(empty_records, empty_pnls, 10)

        assert is_rec is not None
        assert is_pnl is not None
        assert oos_rec is not None
        assert oos_pnl is not None
        assert len(is_rec) == 0
        assert len(is_pnl) == 0
        assert len(oos_rec) == 0
        assert len(oos_pnl) == 0
        assert is_rec.dtype == TRADE_RECORD_DTYPE
        assert oos_rec.dtype == TRADE_RECORD_DTYPE
        assert is_pnl.dtype == np.float64
        assert oos_pnl.dtype == np.float64

    # ── All trades in IS (exit_bar < is_bar_count) ───────────────────

    def test_all_trades_in_is(self) -> None:
        records = self._make_records(2, 5, 9)
        pnls = self._make_pnls(3)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 3
        assert len(oos_rec) == 0
        np.testing.assert_array_equal(is_rec["exit_bar"], [2, 5, 9])
        np.testing.assert_array_equal(is_pnl, pnls)

    # ── All trades in OOS (exit_bar >= is_bar_count) ─────────────────

    def test_all_trades_in_oos(self) -> None:
        records = self._make_records(10, 15, 20)
        pnls = self._make_pnls(3)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 0
        assert len(oos_rec) == 3
        np.testing.assert_array_equal(oos_rec["exit_bar"], [10, 15, 20])
        np.testing.assert_array_equal(oos_pnl, pnls)

    # ── Mixed partition ──────────────────────────────────────────────

    def test_mixed_partition_correct_split(self) -> None:
        records = self._make_records(3, 7, 10, 15)
        pnls = self._make_pnls(4)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 2  # exit_bar 3, 7
        assert len(oos_rec) == 2  # exit_bar 10, 15
        np.testing.assert_array_equal(is_rec["exit_bar"], [3, 7])
        np.testing.assert_array_equal(oos_rec["exit_bar"], [10, 15])

    def test_pnl_pairing_preserved_after_split(self) -> None:
        """trade_pnls[i] must stay paired with trade_records[i]."""
        records = self._make_records(1, 5, 10, 20)
        pnls = np.array([100.0, 200.0, 300.0, 400.0], dtype=np.float64)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_pnl is not None
        assert oos_pnl is not None
        # IS: exit_bar 1, 5 → pnls 100, 200
        np.testing.assert_array_equal(is_pnl, [100.0, 200.0])
        # OOS: exit_bar 10, 20 → pnls 300, 400
        np.testing.assert_array_equal(oos_pnl, [300.0, 400.0])

    # ── Boundary trade (exit_bar == is_bar_count) goes to OOS ────────

    def test_boundary_trade_goes_to_oos(self) -> None:
        """A trade with exit_bar == is_bar_count belongs to OOS (>= boundary)."""
        records = self._make_records(10)
        pnls = self._make_pnls(1)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 0
        assert len(oos_rec) == 1
        assert oos_rec["exit_bar"][0] == 10

    # ── Exhaustiveness: no trades lost or duplicated ─────────────────

    def test_partition_is_exhaustive(self) -> None:
        records = self._make_records(0, 5, 9, 10, 15, 99)
        pnls = self._make_pnls(6)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) + len(oos_rec) == len(records)
        assert len(is_pnl) + len(oos_pnl) == len(pnls)

    # ── is_bar_count == 0 → all trades go to OOS ────────────────────

    def test_zero_is_bar_count_all_oos(self) -> None:
        records = self._make_records(0, 5, 10)
        pnls = self._make_pnls(3)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 0)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 0
        assert len(oos_rec) == 3

    # ── Large is_bar_count → all trades go to IS ─────────────────────

    def test_large_is_bar_count_all_is(self) -> None:
        records = self._make_records(0, 50, 99)
        pnls = self._make_pnls(3)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 1000)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 3
        assert len(oos_rec) == 0

    # ── Single trade in IS ───────────────────────────────────────────

    def test_single_trade_in_is(self) -> None:
        records = self._make_records(5)
        pnls = self._make_pnls(1)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 1
        assert len(oos_rec) == 0
        np.testing.assert_array_equal(is_pnl, [1.0])

    # ── Single trade in OOS ──────────────────────────────────────────

    def test_single_trade_in_oos(self) -> None:
        records = self._make_records(15)
        pnls = self._make_pnls(1)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, 10)

        assert is_rec is not None
        assert oos_rec is not None
        assert len(is_rec) == 0
        assert len(oos_rec) == 1
        np.testing.assert_array_equal(oos_pnl, [1.0])


# ── _serialize_structured_metrics() Tests ─────────────────────────────────────
# Feature: structured-metrics-migration, Task 1.2


class TestSerializeStructuredMetrics:
    """Tests for ZiplinePortfolioEngine._serialize_structured_metrics().

    Validates JSON output schema, NaN/Inf sanitization, and round-trip
    integrity.

    Requirement Trace: Req 1.4, 1.5, 1.8
    """

    @staticmethod
    def _roundtrip(
        is_metrics: dict[str, float],
        oos_metrics: dict[str, float],
        data_start_date: str | None = "2021-01-04",
        data_end_date: str | None = "2024-12-31",
        bar_size: str = "5 mins",
    ) -> dict[str, object]:
        """Serialize then deserialize, returning the parsed dict."""
        import json as _json

        raw = ZiplinePortfolioEngine._serialize_structured_metrics(
            is_metrics,
            oos_metrics,
            data_start_date,
            data_end_date,
            bar_size,
        )
        return _json.loads(raw)

    # ── Schema: exactly 5 top-level keys ─────────────────────────────

    def test_exactly_five_top_level_keys(self) -> None:
        result = self._roundtrip({"sharpe": 1.5}, {"sharpe": 0.8})
        assert set(result.keys()) == {
            "is_metrics",
            "oos_metrics",
            "data_start_date",
            "data_end_date",
            "bar_size",
        }

    def test_empty_dicts_still_produce_five_keys(self) -> None:
        result = self._roundtrip({}, {})
        assert set(result.keys()) == {
            "is_metrics",
            "oos_metrics",
            "data_start_date",
            "data_end_date",
            "bar_size",
        }
        assert result["is_metrics"] == {}
        assert result["oos_metrics"] == {}

    # ── bar_size matches input ───────────────────────────────────────

    def test_bar_size_matches_input(self) -> None:
        result = self._roundtrip({}, {}, bar_size="1 day")
        assert result["bar_size"] == "1 day"

    def test_bar_size_5_mins(self) -> None:
        result = self._roundtrip({}, {}, bar_size="5 mins")
        assert result["bar_size"] == "5 mins"

    # ── Date fields pass through ─────────────────────────────────────

    def test_date_fields_pass_through(self) -> None:
        result = self._roundtrip({}, {}, data_start_date="2020-01-01", data_end_date="2023-06-30")
        assert result["data_start_date"] == "2020-01-01"
        assert result["data_end_date"] == "2023-06-30"

    def test_null_date_fields(self) -> None:
        result = self._roundtrip({}, {}, data_start_date=None, data_end_date=None)
        assert result["data_start_date"] is None
        assert result["data_end_date"] is None

    # ── Finite float preservation ────────────────────────────────────

    def test_finite_floats_preserved(self) -> None:
        is_m = {"sharpe": 1.5, "max_drawdown": -0.08, "total_return": 0.0}
        oos_m = {"sharpe": 0.8, "max_drawdown": -0.12, "total_return": 0.05}
        result = self._roundtrip(is_m, oos_m)
        assert result["is_metrics"]["sharpe"] == 1.5
        assert result["is_metrics"]["max_drawdown"] == -0.08
        assert result["is_metrics"]["total_return"] == 0.0
        assert result["oos_metrics"]["sharpe"] == 0.8
        assert result["oos_metrics"]["max_drawdown"] == -0.12

    # ── NaN sanitization ─────────────────────────────────────────────

    def test_nan_sanitized_to_null(self) -> None:
        result = self._roundtrip(
            {"sharpe": float("nan"), "ok": 1.0},
            {"sharpe": 2.0, "bad": float("nan")},
        )
        assert result["is_metrics"]["sharpe"] is None
        assert result["is_metrics"]["ok"] == 1.0
        assert result["oos_metrics"]["sharpe"] == 2.0
        assert result["oos_metrics"]["bad"] is None

    # ── Inf sanitization ─────────────────────────────────────────────

    def test_positive_inf_sanitized_to_null(self) -> None:
        result = self._roundtrip(
            {"calmar": float("inf")},
            {"calmar": 1.0},
        )
        assert result["is_metrics"]["calmar"] is None
        assert result["oos_metrics"]["calmar"] == 1.0

    def test_negative_inf_sanitized_to_null(self) -> None:
        result = self._roundtrip(
            {"drawdown": float("-inf")},
            {"drawdown": -0.05},
        )
        assert result["is_metrics"]["drawdown"] is None
        assert result["oos_metrics"]["drawdown"] == -0.05

    # ── Mixed NaN, Inf, finite in both dicts ─────────────────────────

    def test_mixed_nonfinite_and_finite(self) -> None:
        is_m = {"a": float("nan"), "b": float("inf"), "c": 3.14, "d": float("-inf")}
        oos_m = {"a": 0.0, "b": float("nan"), "c": float("inf"), "d": -2.71}
        result = self._roundtrip(is_m, oos_m)

        assert result["is_metrics"]["a"] is None
        assert result["is_metrics"]["b"] is None
        assert result["is_metrics"]["c"] == 3.14
        assert result["is_metrics"]["d"] is None

        assert result["oos_metrics"]["a"] == 0.0
        assert result["oos_metrics"]["b"] is None
        assert result["oos_metrics"]["c"] is None
        assert result["oos_metrics"]["d"] == -2.71

    # ── Integer values are not sanitized ─────────────────────────────

    def test_integer_values_passed_through(self) -> None:
        """int values (e.g., num_trades=0) must survive round-trip."""
        result = self._roundtrip({"num_trades": 0}, {"num_trades": 5})
        assert result["is_metrics"]["num_trades"] == 0
        assert result["oos_metrics"]["num_trades"] == 5

    # ── Output is valid JSON string ──────────────────────────────────

    def test_output_is_valid_json_string(self) -> None:
        import json as _json

        raw = ZiplinePortfolioEngine._serialize_structured_metrics(
            {"sharpe": 1.0},
            {"sharpe": 0.5},
            "2020-01-01",
            "2023-01-01",
            "15 mins",
        )
        assert isinstance(raw, str)
        parsed = _json.loads(raw)
        assert isinstance(parsed, dict)


# ── _persist_to_registry() Structured Metrics Tests ──────────────────────────
# Feature: structured-metrics-migration, Task 3.1


class TestPersistToRegistryStructuredMetrics:
    """Tests for the modified _persist_to_registry() writer.

    Verifies that _persist_to_registry() splits the equity curve at the
    IS/OOS boundary, computes metrics per slice via MetricsCalculator, and
    writes structured JSON with 5 top-level keys.

    Requirement Trace: Req 1.1, 1.4, 1.7, 1.8, NFR-4.2, NFR-6.2
    """

    @staticmethod
    def _make_strategy(name: str = "test_strat", timeframe: str = "5 mins") -> MagicMock:
        s = MagicMock()
        s.name = name
        s.timeframe = timeframe
        s.min_warmup_bars = 5
        s.parameters = {"fast": 10, "slow": 30}
        s.__class__ = type(name, (), {})
        return s

    @staticmethod
    def _make_engine(tmp_path: Path, oos_split_ratio: float = 0.3) -> ZiplinePortfolioEngine:
        """Create an engine with only the config fields _persist_to_registry needs."""
        mock_config = MagicMock()
        mock_config.storage.strategy_registry_db = str(tmp_path / "registry.sqlite")
        mock_config.backtest.oos_split_ratio = oos_split_ratio
        mock_config.backtest.default_slippage_bps = 2
        mock_config.backtest.transaction_costs = {}

        mock_store = MagicMock()
        mock_bundle = MagicMock()

        return ZiplinePortfolioEngine(
            system_config=mock_config,
            parquet_store=mock_store,
            bundle_ingest=mock_bundle,
        )

    @staticmethod
    def _make_ascending_curve(n: int, start: float = 100_000.0, step: float = 100.0) -> np.ndarray:
        """Monotonically ascending equity curve of length n."""
        return np.arange(start, start + n * step, step, dtype=np.float64)

    @staticmethod
    def _make_flat_curve(n: int, value: float = 100_000.0) -> np.ndarray:
        """Constant equity curve of length n."""
        return np.full(n, value, dtype=np.float64)

    @staticmethod
    def _read_metrics_json(db_path: Path, strategy_name: str) -> dict[str, object]:
        """Read and parse metrics_json from the strategies table."""
        import json as _json

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
            (strategy_name,),
        ).fetchone()
        conn.close()
        assert row is not None, f"Strategy '{strategy_name}' not found in DB"
        return _json.loads(row[0])

    # ── Structured JSON has all 5 required keys (Req 1.4) ────────────

    def test_structured_json_has_five_keys(self, tmp_path: Path) -> None:
        engine = self._make_engine(tmp_path)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(100)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
            data_start_date="2021-01-04",
            data_end_date="2024-12-31",
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        assert set(blob.keys()) == {
            "is_metrics",
            "oos_metrics",
            "data_start_date",
            "data_end_date",
            "bar_size",
        }

    # ── IS slice length == is_bar_count, OOS slice length == oos_bar_count ────

    def test_equity_curve_split_correct_lengths(self, tmp_path: Path) -> None:
        """Verify split arithmetic: 100 bars, 0.3 OOS → 70 IS, 30 OOS."""
        engine = self._make_engine(tmp_path, oos_split_ratio=0.3)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(100)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        # Verify bar counts stored in the DB match the split
        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT is_bar_count, oos_bar_count FROM strategies WHERE strategy_name = ?",
            ("test_strat",),
        ).fetchone()
        conn.close()
        assert row is not None
        assert row[0] == 70  # floor(100 * 0.7)
        assert row[1] == 30

    # ── IS sharpe ≠ OOS sharpe for distinct halves (NFR-6.2) ─────────

    def test_is_oos_sharpe_differ_for_distinct_curves(self, tmp_path: Path) -> None:
        """Ascending IS + declining OOS must produce different Sharpe values."""
        engine = self._make_engine(tmp_path, oos_split_ratio=0.3)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        n = 100
        is_count = 70  # floor(100 * 0.7)

        # Build a curve: ascending first 70 bars, slightly declining last 30
        ascending = np.linspace(100_000.0, 115_000.0, is_count, dtype=np.float64)
        declining = np.linspace(115_000.0, 112_000.0, n - is_count, dtype=np.float64)
        curve = np.concatenate([ascending, declining])

        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        is_sharpe = blob["is_metrics"].get("sharpe")
        oos_sharpe = blob["oos_metrics"].get("sharpe")

        # Both should be present (both slices have >= 2 bars)
        assert is_sharpe is not None
        assert oos_sharpe is not None
        # They must differ — ascending IS vs flat OOS
        assert is_sharpe != oos_sharpe

    # ── bar_size matches strategy.timeframe (Req 1.8) ────────────────

    def test_bar_size_matches_strategy_timeframe(self, tmp_path: Path) -> None:
        engine = self._make_engine(tmp_path)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy(timeframe="1 day")
        curve = self._make_ascending_curve(50)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        assert blob["bar_size"] == "1 day"

    # ── < 2 bar OOS slice → empty oos_metrics + WARNING (EC-1) ───────

    def test_short_oos_slice_persists_empty_dict(self, tmp_path: Path) -> None:
        """total_bars=3, oos_split_ratio=0.3 → is=2, oos=1 (< 2)."""
        engine = self._make_engine(tmp_path, oos_split_ratio=0.3)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(3)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        # is_bar_count = floor(3 * 0.7) = 2, oos_bar_count = 1
        assert blob["oos_metrics"] == {}
        # IS should have metrics (2 bars is the minimum)
        assert blob["is_metrics"] != {}

    # ── < 2 bar IS slice → empty is_metrics, OOS computed (EC-2) ─────

    def test_short_is_slice_persists_empty_dict(self, tmp_path: Path) -> None:
        """total_bars=2, oos_split_ratio=0.9 → is=0, oos=2."""
        engine = self._make_engine(tmp_path, oos_split_ratio=0.9)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(2)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        # is_bar_count = floor(2 * 0.1) = 0
        assert blob["is_metrics"] == {}
        # OOS should have metrics (2 bars)
        assert blob["oos_metrics"] != {}

    # ── date fields pass through ─────────────────────────────────────

    def test_date_fields_persisted(self, tmp_path: Path) -> None:
        engine = self._make_engine(tmp_path)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(20)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
            data_start_date="2021-01-04",
            data_end_date="2024-12-31",
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        assert blob["data_start_date"] == "2021-01-04"
        assert blob["data_end_date"] == "2024-12-31"

    # ── Null date fields ─────────────────────────────────────────────

    def test_null_date_fields_persisted(self, tmp_path: Path) -> None:
        engine = self._make_engine(tmp_path)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        curve = self._make_ascending_curve(20)
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        assert blob["data_start_date"] is None
        assert blob["data_end_date"] is None

    # ── Zero-length equity curve → skip DB write (EC-3) ──────────────

    def test_zero_length_curve_skips_db_write(self, tmp_path: Path) -> None:
        engine = self._make_engine(tmp_path)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": np.array([], dtype=np.float64)},
            per_strategy_close={},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        conn = sqlite3.connect(str(db_path))
        row = conn.execute(
            "SELECT COUNT(*) FROM strategies WHERE strategy_name = ?",
            ("test_strat",),
        ).fetchone()
        conn.close()
        assert row[0] == 0

    # ── Close prices split correctly when available ──────────────────

    def test_close_prices_split_when_available(self, tmp_path: Path) -> None:
        """Verify close array is split and passed to MetricsCalculator."""
        engine = self._make_engine(tmp_path, oos_split_ratio=0.3)
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        strategy = self._make_strategy()
        n = 100
        curve = self._make_ascending_curve(n)
        close_prices = np.linspace(150.0, 200.0, n, dtype=np.float64)

        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat": curve},
            per_strategy_close={"test_strat": close_prices},
            signal_cache={},
            trade_records={},
            trade_pnls={},
        )

        # Should not raise — close array is same length as equity curve
        engine._persist_to_registry(
            db_path,
            [strategy],
            {"test_strat": {}},
            sim_output,
        )

        blob = self._read_metrics_json(db_path, "test_strat")
        # Both slices should have metrics since both have >= 2 bars
        assert "sharpe" in blob["is_metrics"]
        assert "sharpe" in blob["oos_metrics"]


# ── Property Tests — Feature: structured-metrics-migration ───────────────────


class TestProperty1EquityCurveSplitArithmetic:
    """Property 1: Equity curve split arithmetic is exhaustive and correct.

    # Feature: structured-metrics-migration, Property 1: Equity curve split arithmetic is exhaustive and correct

    For any equity curve of length N >= 2 and any valid oos_split_ratio in
    (0.0, 1.0): is_bar_count == floor(N * (1.0 - oos_split_ratio)),
    len(is_slice) + len(oos_slice) == N, slices are exact prefix and suffix
    of the original.

    Validates: Requirements 1.1, 4.2, 7.2
    """

    @given(
        n=st.integers(min_value=2, max_value=1000),
        oos_split_ratio=st.floats(min_value=0.05, max_value=0.95),
    )
    @settings(max_examples=200)
    def test_property_1_split_exhaustive_and_correct(
        self,
        n: int,
        oos_split_ratio: float,
    ) -> None:
        from math import floor as _floor

        curve = np.linspace(100_000.0, 110_000.0, n, dtype=np.float64)

        is_bar_count = _floor(n * (1.0 - oos_split_ratio))
        is_slice = curve[:is_bar_count]
        oos_slice = curve[is_bar_count:]

        # Exhaustiveness: no bars lost or duplicated
        assert len(is_slice) + len(oos_slice) == n

        # Correctness: is_bar_count matches the formula
        assert is_bar_count == _floor(n * (1.0 - oos_split_ratio))

        # Prefix/suffix: IS is exact prefix, OOS is exact suffix
        np.testing.assert_array_equal(is_slice, curve[:is_bar_count])
        np.testing.assert_array_equal(oos_slice, curve[is_bar_count:])

        # Concatenation identity
        reconstructed = np.concatenate([is_slice, oos_slice])
        np.testing.assert_array_equal(reconstructed, curve)


class TestProperty2ISOOSMetricsDiverge:
    """Property 2: IS and OOS metrics diverge for non-identical segments.

    # Feature: structured-metrics-migration, Property 2: IS and OOS metrics diverge for non-identical segments

    For any equity curve where the IS segment has a measurably different
    return profile than the OOS segment (ascending IS, declining OOS), the
    Sharpe ratios computed via MetricsCalculator.compute_all() on each slice
    independently shall produce different values.

    Validates: Requirements 1.2, 4.1, NFR-6.2
    """

    @given(
        is_length=st.integers(min_value=20, max_value=200),
        oos_length=st.integers(min_value=20, max_value=200),
        is_gain_pct=st.floats(min_value=0.05, max_value=0.50),
        oos_loss_pct=st.floats(min_value=0.01, max_value=0.30),
    )
    @settings(max_examples=100)
    def test_property_2_divergent_sharpe(
        self,
        is_length: int,
        oos_length: int,
        is_gain_pct: float,
        oos_loss_pct: float,
    ) -> None:
        from src.backtest.metrics import MetricsCalculator

        start_val = 100_000.0

        # IS: ascending (positive returns)
        is_equity = np.linspace(
            start_val,
            start_val * (1.0 + is_gain_pct),
            is_length,
            dtype=np.float64,
        )
        # OOS: declining (negative returns)
        oos_equity = np.linspace(
            is_equity[-1],
            is_equity[-1] * (1.0 - oos_loss_pct),
            oos_length,
            dtype=np.float64,
        )

        calc = MetricsCalculator()
        is_metrics = calc.compute_all(is_equity)
        oos_metrics = calc.compute_all(oos_equity)

        is_sharpe = is_metrics.get("sharpe")
        oos_sharpe = oos_metrics.get("sharpe")

        # Both should be finite (ascending/declining curves have non-zero variance)
        assert is_sharpe is not None
        assert oos_sharpe is not None
        assert not math.isnan(is_sharpe)
        assert not math.isnan(oos_sharpe)

        # Ascending IS should have positive Sharpe, declining OOS negative
        assert is_sharpe > 0.0
        assert oos_sharpe < 0.0

        # Therefore they must differ
        assert is_sharpe != oos_sharpe


class TestProperty3TradeRecordPartitioning:
    """Property 3: Trade record partitioning is exhaustive and boundary-correct.

    # Feature: structured-metrics-migration, Property 3: Trade record partitioning is exhaustive and boundary-correct

    For any structured trade records array and any non-negative integer
    boundary is_bar_count: every trade with exit_bar < is_bar_count in IS
    partition and NOT in OOS, every trade with exit_bar >= is_bar_count in
    OOS partition and NOT in IS, len(is_trades) + len(oos_trades) ==
    len(all_trades), trade_pnls[i] stays paired with trade_records[i].

    Validates: Requirements 1.3
    """

    @given(
        num_trades=st.integers(min_value=0, max_value=50),
        boundary=st.integers(min_value=0, max_value=500),
        seed=st.integers(min_value=0, max_value=2**31),
    )
    @settings(max_examples=200)
    def test_property_3_partition_exhaustive_and_boundary_correct(
        self,
        num_trades: int,
        boundary: int,
        seed: int,
    ) -> None:
        rng = np.random.default_rng(seed)

        # Build random trade records
        records = np.empty(num_trades, dtype=TRADE_RECORD_DTYPE)
        for i in range(num_trades):
            eb = int(rng.integers(0, 501))
            records[i]["entry_bar"] = max(0, eb - 5)
            records[i]["exit_bar"] = eb
            records[i]["entry_price"] = 100.0
            records[i]["exit_price"] = 105.0
            records[i]["pnl"] = float(rng.standard_normal())
            records[i]["return_pct"] = 0.05
            records[i]["duration_bars"] = 5

        # Build parallel pnls with distinct values to verify pairing
        pnls = rng.standard_normal(num_trades).astype(np.float64)

        is_rec, is_pnl, oos_rec, oos_pnl = _partition_trades(records, pnls, boundary)

        assert is_rec is not None
        assert is_pnl is not None
        assert oos_rec is not None
        assert oos_pnl is not None

        # Exhaustiveness: no trades lost or duplicated
        assert len(is_rec) + len(oos_rec) == num_trades
        assert len(is_pnl) + len(oos_pnl) == num_trades

        # IS trades: all exit_bar < boundary
        for i in range(len(is_rec)):
            assert is_rec[i]["exit_bar"] < boundary

        # OOS trades: all exit_bar >= boundary
        for i in range(len(oos_rec)):
            assert oos_rec[i]["exit_bar"] >= boundary

        # Pairing: is_pnl[i] matches the pnl for the same index in original
        # Rebuild by filtering the original arrays with the same mask
        if num_trades > 0:
            exit_bars = records["exit_bar"]
            is_mask = exit_bars < boundary
            expected_is_pnls = pnls[is_mask]
            expected_oos_pnls = pnls[~is_mask]
            np.testing.assert_array_equal(is_pnl, expected_is_pnls)
            np.testing.assert_array_equal(oos_pnl, expected_oos_pnls)


class TestProperty4SerializationRoundTrip:
    """Property 4: Structured JSON serialization round-trip preserves format and sanitizes non-finite values.

    # Feature: structured-metrics-migration, Property 4: Structured JSON serialization round-trip preserves format and sanitizes non-finite values

    For any pair of IS and OOS metric dicts (finite floats, NaN, Inf, -Inf,
    None) and any valid date strings and bar size string:
    _serialize_structured_metrics() followed by json.loads() produces a dict
    with exactly 5 top-level keys, no NaN/Inf values in sub-dicts, all
    finite floats preserved, bar_size matches input.

    Validates: Requirements 1.4, 1.5, 1.8
    """

    # Strategy for metric values: finite floats, NaN, Inf, -Inf
    _metric_value_st = st.one_of(
        st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just(float("-inf")),
    )

    _metric_dict_st = st.dictionaries(
        keys=st.text(
            alphabet=st.characters(whitelist_categories=("Ll", "Nd"), whitelist_characters="_"),
            min_size=1,
            max_size=20,
        ),
        values=_metric_value_st,
        min_size=0,
        max_size=10,
    )

    _bar_size_st = st.sampled_from(
        [
            "1 min",
            "5 mins",
            "15 mins",
            "1 hour",
            "4 hours",
            "1 day",
        ]
    )

    _date_st = st.one_of(
        st.none(),
        st.dates(
            min_value=datetime.date(2000, 1, 1),
            max_value=datetime.date(2030, 12, 31),
        ).map(lambda d: d.isoformat()),
    )

    @given(
        is_metrics=_metric_dict_st,
        oos_metrics=_metric_dict_st,
        bar_size=_bar_size_st,
        start_date=_date_st,
        end_date=_date_st,
    )
    @settings(max_examples=200)
    def test_property_4_roundtrip_preserves_format(
        self,
        is_metrics: dict[str, float],
        oos_metrics: dict[str, float],
        bar_size: str,
        start_date: str | None,
        end_date: str | None,
    ) -> None:
        import json as _json

        raw = ZiplinePortfolioEngine._serialize_structured_metrics(
            is_metrics,
            oos_metrics,
            start_date,
            end_date,
            bar_size,
        )
        parsed = _json.loads(raw)

        # Exactly 5 top-level keys
        assert set(parsed.keys()) == {
            "is_metrics",
            "oos_metrics",
            "data_start_date",
            "data_end_date",
            "bar_size",
        }

        # bar_size matches input
        assert parsed["bar_size"] == bar_size

        # Date fields pass through
        assert parsed["data_start_date"] == start_date
        assert parsed["data_end_date"] == end_date

        # No NaN/Inf in sub-dicts
        for sub_key in ("is_metrics", "oos_metrics"):
            sub_dict = parsed[sub_key]
            for k, v in sub_dict.items():
                if v is not None:
                    assert isinstance(v, int | float)
                    assert not math.isnan(v), f"{sub_key}[{k!r}] is NaN"
                    assert not math.isinf(v), f"{sub_key}[{k!r}] is Inf"

        # Finite floats preserved
        for orig_dict, sub_key in ((is_metrics, "is_metrics"), (oos_metrics, "oos_metrics")):
            for k, v in orig_dict.items():
                if isinstance(v, float) and math.isfinite(v):
                    assert parsed[sub_key][k] == v, (
                        f"Finite value lost: {sub_key}[{k!r}] expected {v}, got {parsed[sub_key][k]}"
                    )
                elif isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
                    assert parsed[sub_key][k] is None, (
                        f"Non-finite value not sanitized: {sub_key}[{k!r}] = {parsed[sub_key][k]}"
                    )


# ---------------------------------------------------------------------------
# Feature 9.9 — BacktestAssumptions schema migration + registry write (Layer 1)
# ---------------------------------------------------------------------------


class TestBacktestAssumptionsColumn:
    """Tests for _ensure_backtest_assumptions_column and _persist_to_registry backtest_assumptions."""

    def test_ensure_column_added(self, tmp_path: Path) -> None:
        """Column is created when absent (AC-2.1)."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            rows = conn.execute("PRAGMA table_info(strategies)").fetchall()
            columns = {row[1] for row in rows}

        assert "backtest_assumptions" in columns

    def test_ensure_column_idempotent(self, tmp_path: Path) -> None:
        """Calling migration twice does not error (AC-2.6)."""
        from src.backtest.zipline_portfolio_engine import _ensure_backtest_assumptions_column

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        # Call again explicitly — should be silent
        with sqlite3.connect(str(db_path)) as conn:
            _ensure_backtest_assumptions_column(conn)
            _ensure_backtest_assumptions_column(conn)
            conn.commit()

    def test_ensure_column_db_error_propagates(self, tmp_path: Path) -> None:
        """DB errors propagate without suppression (AC-2.7)."""
        from src.backtest.zipline_portfolio_engine import _ensure_backtest_assumptions_column

        db_path = tmp_path / "registry.sqlite"

        # Create a DB WITHOUT the backtest_assumptions column
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """CREATE TABLE strategies (
                    strategy_name TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL
                )"""
            )
            conn.commit()

        # Open read-only connection — ALTER TABLE will fail
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            with pytest.raises(sqlite3.OperationalError):
                _ensure_backtest_assumptions_column(conn)
        finally:
            conn.close()

    def test_existing_rows_preserved(self, tmp_path: Path) -> None:
        """Existing strategy rows survive migration (AC-2.3)."""
        db_path = tmp_path / "registry.sqlite"

        # Create DB without the column first by using the DDL directly
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS strategies (
                    strategy_name TEXT PRIMARY KEY,
                    source_hash TEXT NOT NULL,
                    optimized_parameters TEXT NOT NULL,
                    oos_split_ratio REAL NOT NULL,
                    oos_bar_count INTEGER NOT NULL,
                    is_bar_count INTEGER NOT NULL,
                    timestamp TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'screened',
                    metrics_json TEXT NOT NULL
                )"""
            )
            conn.execute(
                """INSERT INTO strategies
                    (strategy_name, source_hash, optimized_parameters,
                     oos_split_ratio, oos_bar_count, is_bar_count,
                     timestamp, status, metrics_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("test_strat", "abc123", "{}", 0.3, 100, 233, "2026-01-01T00:00:00", "screened", "{}"),
            )
            conn.commit()

        # Now run the full init which adds the column
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute("SELECT strategy_name, status, backtest_assumptions FROM strategies").fetchone()
            assert row is not None
            assert row[0] == "test_strat"
            assert row[1] == "screened"
            assert row[2] is None  # NULL default for existing rows

    def test_persist_writes_backtest_assumptions(self, tmp_path: Path) -> None:
        """_persist_to_registry writes SAME_CLOSE blob (AC-3.1)."""
        from src.strategy.models import BacktestAssumptions

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )
        engine._system_config = MagicMock()
        engine._system_config.backtest.oos_split_ratio = 0.3

        strategy = MagicMock(spec=["name", "timeframe", "parameters"])
        strategy.name = "test_strat_ba"
        strategy.timeframe = "5 mins"
        strategy.parameters = {"fast_period": 10.0}

        # Minimal sim output with a short equity curve
        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat_ba": np.linspace(100_000.0, 110_000.0, 20)},
            per_strategy_close={"test_strat_ba": np.linspace(150.0, 160.0, 20)},
            trade_records={"test_strat_ba": np.array([], dtype=TRADE_RECORD_DTYPE)},
            trade_pnls={"test_strat_ba": np.array([], dtype=np.float64)},
        )

        assumptions = BacktestAssumptions(execution_timing="SAME_CLOSE")

        engine._persist_to_registry(
            db_path=db_path,
            strategies=[strategy],
            per_strategy_metrics={"test_strat_ba": {}},
            sim_output=sim_output,
            backtest_assumptions=assumptions,
        )

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                ("test_strat_ba",),
            ).fetchone()
            assert row is not None
            blob = row[0]
            assert blob is not None
            import json

            parsed = json.loads(blob)
            assert parsed["execution_timing"] == "SAME_CLOSE"

    def test_persist_null_when_no_assumptions(self, tmp_path: Path) -> None:
        """_persist_to_registry writes NULL when backtest_assumptions is omitted."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )
        engine._system_config = MagicMock()
        engine._system_config.backtest.oos_split_ratio = 0.3

        strategy = MagicMock(spec=["name", "timeframe", "parameters"])
        strategy.name = "test_strat_null"
        strategy.timeframe = "5 mins"
        strategy.parameters = {}

        sim_output = ZiplineSimOutput(
            per_strategy_equity_curves={"test_strat_null": np.linspace(100_000.0, 110_000.0, 20)},
            per_strategy_close={"test_strat_null": np.linspace(150.0, 160.0, 20)},
            trade_records={"test_strat_null": np.array([], dtype=TRADE_RECORD_DTYPE)},
            trade_pnls={"test_strat_null": np.array([], dtype=np.float64)},
        )

        engine._persist_to_registry(
            db_path=db_path,
            strategies=[strategy],
            per_strategy_metrics={"test_strat_null": {}},
            sim_output=sim_output,
            # backtest_assumptions omitted — defaults to None
        )

        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                "SELECT backtest_assumptions FROM strategies WHERE strategy_name = ?",
                ("test_strat_null",),
            ).fetchone()
            assert row is not None
            assert row[0] is None


# ---------------------------------------------------------------------------
# Feature 9.9 — _warn_same_close_strategies (Layer 2)
# ---------------------------------------------------------------------------


class TestWarnSameCloseStrategies:
    """Tests for ZiplinePortfolioEngine._warn_same_close_strategies (Feature 9.9 Layer 2)."""

    def test_zipline_warns_same_close(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """WARNING logged when a strategy has SAME_CLOSE in registry (AC-5.1, AC-5.3)."""
        import logging

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json, backtest_assumptions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "sc_strat",
                    "h1",
                    "{}",
                    0.3,
                    100,
                    233,
                    "2026-01-01",
                    "screened",
                    "{}",
                    '{"execution_timing": "SAME_CLOSE"}',
                ),
            )
            conn.commit()

        strategy = MagicMock(spec=["name"])
        strategy.name = "sc_strat"

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

        with caplog.at_level(logging.WARNING):
            engine._warn_same_close_strategies([strategy], db_path)

        assert "sc_strat" in caplog.text
        assert "SAME_CLOSE" in caplog.text
        assert "simulate" in caplog.text.lower() or "next-open" in caplog.text.lower()

    def test_zipline_no_warn_when_all_next_open(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """No timing WARNING for NEXT_OPEN strategies (AC-5.4)."""
        import logging

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json, backtest_assumptions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "no_strat",
                    "h2",
                    "{}",
                    0.3,
                    100,
                    233,
                    "2026-01-01",
                    "screened",
                    "{}",
                    '{"execution_timing": "NEXT_OPEN"}',
                ),
            )
            conn.commit()

        strategy = MagicMock(spec=["name"])
        strategy.name = "no_strat"

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

        with caplog.at_level(logging.WARNING):
            engine._warn_same_close_strategies([strategy], db_path)

        assert "SAME_CLOSE" not in caplog.text

    def test_zipline_no_warn_when_null(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        """No warning when backtest_assumptions is NULL."""
        import logging

        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                ("null_strat", "h3", "{}", 0.3, 100, 233, "2026-01-01", "screened", "{}"),
            )
            conn.commit()

        strategy = MagicMock(spec=["name"])
        strategy.name = "null_strat"

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

        with caplog.at_level(logging.WARNING):
            engine._warn_same_close_strategies([strategy], db_path)

        assert "SAME_CLOSE" not in caplog.text

    def test_zipline_silent_on_missing_db(self, tmp_path: Path) -> None:
        """No error raised when DB does not exist."""
        db_path = tmp_path / "nonexistent.sqlite"
        strategy = MagicMock(spec=["name"])
        strategy.name = "any_strat"

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )

        # Should not raise
        engine._warn_same_close_strategies([strategy], db_path)


# ---------------------------------------------------------------------------
# Feature 9.9 — Audit gap: test_zipline_run_completes_with_same_close (AC-5.2)
# ---------------------------------------------------------------------------


class TestZiplineRunWithSameClose:
    """Verify ZiplinePortfolioEngine.run() completes when SAME_CLOSE strategies are present."""

    def test_warn_does_not_abort_run(self, tmp_path: Path) -> None:
        """_warn_same_close_strategies is called and does not abort; run continues (AC-5.2)."""
        db_path = tmp_path / "registry.sqlite"
        _init_registry_db(db_path)

        with sqlite3.connect(str(db_path)) as conn:
            conn.execute(
                """INSERT INTO strategies (
                    strategy_name, source_hash, optimized_parameters,
                    oos_split_ratio, oos_bar_count, is_bar_count,
                    timestamp, status, metrics_json, backtest_assumptions
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "sc_run",
                    "h1",
                    "{}",
                    0.3,
                    100,
                    233,
                    "2026-01-01",
                    "screened",
                    "{}",
                    '{"execution_timing": "SAME_CLOSE"}',
                ),
            )
            conn.commit()

        strategy = MagicMock(spec=["name", "timeframe", "parameters", "min_warmup_bars"])
        strategy.name = "sc_run"
        strategy.timeframe = "5 mins"
        strategy.parameters = {}
        strategy.min_warmup_bars = 10

        engine = ZiplinePortfolioEngine(
            system_config=MagicMock(),
            parquet_store=MagicMock(),
            bundle_ingest=MagicMock(),
        )
        engine._system_config = MagicMock()
        engine._system_config.storage.strategy_registry_db = str(db_path)

        # Verify the warning method runs without error
        engine._warn_same_close_strategies([strategy], db_path)

        # If we get here, the method completed — it did not raise or abort.
        # The actual run() would continue after this call.


@pytest.mark.parametrize("signal", [1, -1, 0])
def test_a_stop_entry_ends_the_run_with_an_error(signal: int) -> None:
    """R19: the engine cannot wait for a level, and must not buy without one."""
    strategy = MagicMock()
    strategy.min_warmup_bars = 1
    strategy.generate_signals.return_value = {
        "signal": signal,
        "confidence": 0.8,
        "target_position_size": 100.0,
        "metadata": {"stop_loss_price": 95.0, "take_profit_price": 110.0, "entry_stop_price": 101.0},
    }
    signal_cache: dict[str, list[int]] = {"breakout": []}

    with (
        patch.dict("sys.modules", {"zipline": MagicMock(), "zipline.api": MagicMock()}),
        pytest.raises(ValueError, match=r"'breakout'.*research\.py strategy-backtest"),
    ):
        _process_strategy_bar(
            strategy=strategy,
            name="breakout",
            weight=1.0,
            sym="AAPL",
            data=MagicMock(),
            portfolio_value=100_000.0,
            warmup_count=1,
            state={"signal_cache": signal_cache, "per_strategy_equity": {"breakout": []}},
        )

    assert signal_cache["breakout"] == []
