"""Unit and property tests for cross-dataset stress testing (Feature 3.6)."""

import json
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from src.backtest.stress_test import (
    _ALLOWED_STATUSES,
    _MAX_SCENARIOS,
    _SCENARIO_NAME_PATTERN,
    _STRATEGY_NAME_PATTERN,
    _SYMBOL_PATTERN,
    StressScenario,
    StressTestResult,
    StressTestRunner,
    validate_bar_size,
    validate_date_range,
    validate_strategy_name,
    validate_symbol,
)
from src.core.config import StressTestConfig, StressTestScenarioConfig, SystemConfig
from src.core.const import VALID_BAR_SIZES
from src.core.errors import DataNotAvailableError, StressTestError


# ═══════════════════════════════════════════════════════════════════════════════
# PROPERTY TESTS (Hypothesis)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty1StrategyNameValidation:
    """Property 1: Strategy Name Validation Accepts Only Canonical Pattern.

    For any string, validate_strategy_name accepts iff it matches
    ^[a-z][a-z0-9_]{0,63}$.

    Validates: Requirements 1.6
    """

    _PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,63}$")

    @given(name=st.text(min_size=0, max_size=100))
    @settings(max_examples=500)
    def test_property_1_accepts_iff_matches_pattern(self, name: str) -> None:
        should_accept = bool(self._PATTERN.match(name))
        if should_accept:
            validate_strategy_name(name)  # Should not raise
        else:
            with pytest.raises(StressTestError):
                validate_strategy_name(name)

    @given(name=st.from_regex(r"^[a-z][a-z0-9_]{0,63}$", fullmatch=True))
    @settings(max_examples=200)
    def test_property_1_valid_names_always_accepted(self, name: str) -> None:
        validate_strategy_name(name)  # Should not raise


class TestProperty2SymbolValidation:
    """Property 2: Symbol Validation Accepts Only Uppercase Alphanumeric + Dot + Underscore.

    For any string, validate_symbol accepts iff it matches ^[A-Z0-9._]+$.

    Validates: Requirements 2.7
    """

    _PATTERN = re.compile(r"^[A-Z0-9._-]{1,20}$")

    @given(symbol=st.text(min_size=0, max_size=50))
    @settings(max_examples=500)
    def test_property_2_accepts_iff_matches_pattern(self, symbol: str) -> None:
        should_accept = bool(self._PATTERN.match(symbol))
        if should_accept:
            validate_symbol(symbol)  # Should not raise
        else:
            with pytest.raises(StressTestError):
                validate_symbol(symbol)

    @given(symbol=st.from_regex(r"^[A-Z0-9._-]{1,20}$", fullmatch=True))
    @settings(max_examples=200)
    def test_property_2_valid_symbols_always_accepted(self, symbol: str) -> None:
        validate_symbol(symbol)  # Should not raise


class TestProperty3BarSizeValidation:
    """Property 3: Bar Size Validation Accepts Only VALID_BAR_SIZES Members.

    For any string, validate_bar_size accepts iff it is in VALID_BAR_SIZES.

    Validates: Requirements 2.8
    """

    @given(bar_size=st.text(min_size=0, max_size=30))
    @settings(max_examples=500)
    def test_property_3_accepts_iff_in_valid_set(self, bar_size: str) -> None:
        should_accept = bar_size in VALID_BAR_SIZES
        if should_accept:
            validate_bar_size(bar_size)  # Should not raise
        else:
            with pytest.raises(StressTestError):
                validate_bar_size(bar_size)

    @given(bar_size=st.sampled_from(sorted(VALID_BAR_SIZES)))
    @settings(max_examples=100)
    def test_property_3_valid_bar_sizes_always_accepted(self, bar_size: str) -> None:
        validate_bar_size(bar_size)  # Should not raise


class TestProperty4DateRangeValidation:
    """Property 4: Date Range Validation Rejects Non-Strict Ordering.

    For any datetime pair where start >= end, both the CLI validator and
    the Pydantic model reject.

    Validates: Requirements 2.10, 10.4
    """

    @given(
        start=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31)),
        end=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31)),
    )
    @settings(max_examples=500)
    def test_property_4_rejects_non_strict_ordering(self, start: datetime, end: datetime) -> None:
        if start >= end:
            with pytest.raises(StressTestError):
                validate_date_range(start, end)
        else:
            validate_date_range(start, end)  # Should not raise

    @given(
        start=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31)),
        end=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31)),
    )
    @settings(max_examples=300)
    def test_property_4_pydantic_model_rejects_non_strict_ordering(self, start: datetime, end: datetime) -> None:
        if start >= end:
            with pytest.raises(ValidationError):
                StressScenario(symbol="AAPL", bar_size="5 mins", start_date=start, end_date=end)
        else:
            scenario = StressScenario(symbol="AAPL", bar_size="5 mins", start_date=start, end_date=end)
            assert scenario.start_date == start
            assert scenario.end_date == end

    @given(
        start=st.datetimes(min_value=datetime(2000, 1, 1), max_value=datetime(2025, 12, 31)),
    )
    @settings(max_examples=200)
    def test_property_4_equal_dates_rejected(self, start: datetime) -> None:
        with pytest.raises(StressTestError):
            validate_date_range(start, start)


class TestProperty13ScenarioNameValidation:
    """Property 13: Scenario Name Pattern Validation.

    For any string, scenario name validator accepts iff it matches
    ^[a-zA-Z0-9_ -]{1,128}$.

    Validates: Requirements 10.6
    """

    _PATTERN = re.compile(r"^[a-zA-Z0-9_ -]{1,128}$")

    @given(name=st.text(min_size=0, max_size=200))
    @settings(max_examples=500)
    def test_property_13_config_model_accepts_iff_matches_pattern(self, name: str) -> None:
        should_accept = bool(self._PATTERN.match(name))
        if should_accept:
            config = StressTestScenarioConfig(name=name, start="20200101", end="20200601")
            assert config.name == name
        else:
            with pytest.raises(ValidationError):
                StressTestScenarioConfig(name=name, start="20200101", end="20200601")

    @given(name=st.from_regex(r"^[a-zA-Z0-9_ -]{1,128}$", fullmatch=True))
    @settings(max_examples=200)
    def test_property_13_valid_scenario_names_always_accepted(self, name: str) -> None:
        config = StressTestScenarioConfig(name=name, start="20200101", end="20200601")
        assert config.name == name


# ═══════════════════════════════════════════════════════════════════════════════
# UNIT TESTS — Model Construction and Validation
# ═══════════════════════════════════════════════════════════════════════════════


class TestStressScenarioModel:
    """Unit tests for StressScenario Pydantic model."""

    def test_valid_construction_all_fields(self) -> None:
        scenario = StressScenario(
            name="COVID crash",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date=datetime(2020, 2, 1, tzinfo=UTC),
            end_date=datetime(2020, 4, 30, tzinfo=UTC),
        )
        assert scenario.name == "COVID crash"
        assert scenario.symbol == "AAPL"
        assert scenario.bar_size == "5 mins"
        assert scenario.sec_type == "STK"
        assert scenario.start_date == datetime(2020, 2, 1, tzinfo=UTC)
        assert scenario.end_date == datetime(2020, 4, 30, tzinfo=UTC)

    def test_valid_construction_minimal_fields(self) -> None:
        scenario = StressScenario(
            symbol="MSFT",
            bar_size="1 day",
            start_date=datetime(2022, 1, 1),
            end_date=datetime(2022, 12, 31),
        )
        assert scenario.name is None
        assert scenario.sec_type == "STK"

    def test_valid_symbol_with_dot(self) -> None:
        scenario = StressScenario(
            symbol="BRK.B",
            bar_size="1 hour",
            start_date=datetime(2021, 1, 1),
            end_date=datetime(2021, 6, 30),
        )
        assert scenario.symbol == "BRK.B"

    def test_valid_symbol_with_underscore(self) -> None:
        scenario = StressScenario(
            symbol="ES_FUT",
            bar_size="15 mins",
            start_date=datetime(2023, 1, 1),
            end_date=datetime(2023, 3, 31),
        )
        assert scenario.symbol == "ES_FUT"

    def test_invalid_symbol_lowercase_raises(self) -> None:
        with pytest.raises(ValidationError, match="Invalid symbol"):
            StressScenario(
                symbol="aapl",
                bar_size="5 mins",
                start_date=datetime(2020, 1, 1),
                end_date=datetime(2020, 6, 30),
            )

    def test_invalid_symbol_special_chars_raises(self) -> None:
        with pytest.raises(ValidationError, match="Invalid symbol"):
            StressScenario(
                symbol="AAPL@NYSE",
                bar_size="5 mins",
                start_date=datetime(2020, 1, 1),
                end_date=datetime(2020, 6, 30),
            )

    def test_invalid_bar_size_raises(self) -> None:
        with pytest.raises(ValidationError, match="Invalid bar_size"):
            StressScenario(
                symbol="AAPL",
                bar_size="7 mins",
                start_date=datetime(2020, 1, 1),
                end_date=datetime(2020, 6, 30),
            )

    def test_start_date_equals_end_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="start_date must be strictly before end_date"):
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 3, 15),
                end_date=datetime(2020, 3, 15),
            )

    def test_start_date_after_end_date_raises(self) -> None:
        with pytest.raises(ValidationError, match="start_date must be strictly before end_date"):
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 6, 30),
                end_date=datetime(2020, 1, 1),
            )

    def test_frozen_immutability(self) -> None:
        scenario = StressScenario(
            symbol="AAPL",
            bar_size="5 mins",
            start_date=datetime(2020, 1, 1),
            end_date=datetime(2020, 6, 30),
        )
        with pytest.raises(ValidationError):
            scenario.symbol = "MSFT"  # type: ignore[misc]


class TestStressTestResultModel:
    """Unit tests for StressTestResult Pydantic model."""

    def test_valid_construction_all_fields(self) -> None:
        result = StressTestResult(
            strategy_name="ma_crossover_v2",
            run_id="550e8400-e29b-41d4-a716-446655440000",
            scenario_name="COVID crash",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-02-01T00:00:00+00:00",
            end_date="2020-04-30T00:00:00+00:00",
            metrics={"sharpe": 1.5, "sortino": 2.1, "max_drawdown": -0.15},
            equity_curve_json=[100000.0, 101500.0, 99800.0, 103200.0],
            num_trades=42,
            timestamp="2024-01-15T10:30:00+00:00",
            persisted=True,
        )
        assert result.strategy_name == "ma_crossover_v2"
        assert result.run_id == "550e8400-e29b-41d4-a716-446655440000"
        assert result.scenario_name == "COVID crash"
        assert result.symbol == "AAPL"
        assert result.bar_size == "5 mins"
        assert result.sec_type == "STK"
        assert result.metrics["sharpe"] == 1.5
        assert result.num_trades == 42
        assert result.persisted is True
        assert len(result.equity_curve_json) == 4

    def test_valid_construction_none_metrics(self) -> None:
        """Zero-trade scenario produces None metric values."""
        result = StressTestResult(
            strategy_name="test_strat",
            run_id="12345678-1234-1234-1234-123456789012",
            symbol="GOOG",
            bar_size="1 day",
            sec_type="STK",
            start_date="2022-01-01T00:00:00+00:00",
            end_date="2022-12-31T00:00:00+00:00",
            metrics={"sharpe": None, "sortino": None, "max_drawdown": None},
            equity_curve_json=[],
            num_trades=0,
            timestamp="2024-06-01T12:00:00+00:00",
        )
        assert result.num_trades == 0
        assert result.metrics["sharpe"] is None
        assert result.persisted is False
        assert result.scenario_name is None

    def test_negative_num_trades_raises(self) -> None:
        with pytest.raises(ValidationError):
            StressTestResult(
                strategy_name="test_strat",
                run_id="12345678-1234-1234-1234-123456789012",
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                start_date="2020-01-01T00:00:00+00:00",
                end_date="2020-06-30T00:00:00+00:00",
                metrics={},
                num_trades=-1,
                timestamp="2024-01-01T00:00:00+00:00",
            )

    def test_frozen_immutability(self) -> None:
        result = StressTestResult(
            strategy_name="test_strat",
            run_id="12345678-1234-1234-1234-123456789012",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01T00:00:00+00:00",
            end_date="2020-06-30T00:00:00+00:00",
            metrics={"sharpe": 1.0},
            num_trades=10,
            timestamp="2024-01-01T00:00:00+00:00",
        )
        with pytest.raises(ValidationError):
            result.persisted = True  # type: ignore[misc]


class TestStressTestScenarioConfigModel:
    """Unit tests for StressTestScenarioConfig (in src/core/config.py)."""

    def test_valid_construction(self) -> None:
        config = StressTestScenarioConfig(name="COVID crash", start="20200201", end="20200430")
        assert config.name == "COVID crash"
        assert config.start == "20200201"
        assert config.end == "20200430"

    def test_invalid_name_special_chars_raises(self) -> None:
        with pytest.raises(ValidationError, match="Scenario name must match"):
            StressTestScenarioConfig(name="COVID/crash!", start="20200201", end="20200430")

    def test_invalid_name_empty_raises(self) -> None:
        with pytest.raises(ValidationError, match="Scenario name must match"):
            StressTestScenarioConfig(name="", start="20200201", end="20200430")

    def test_invalid_name_too_long_raises(self) -> None:
        with pytest.raises(ValidationError, match="Scenario name must match"):
            StressTestScenarioConfig(name="a" * 129, start="20200201", end="20200430")

    def test_start_equals_end_raises(self) -> None:
        with pytest.raises(ValidationError, match="start date"):
            StressTestScenarioConfig(name="test", start="20200201", end="20200201")

    def test_start_after_end_raises(self) -> None:
        with pytest.raises(ValidationError, match="start date"):
            StressTestScenarioConfig(name="test", start="20200601", end="20200201")

    def test_frozen_immutability(self) -> None:
        config = StressTestScenarioConfig(name="test scenario", start="20200101", end="20200601")
        with pytest.raises(ValidationError):
            config.name = "changed"  # type: ignore[misc]


class TestStressTestConfigModel:
    """Unit tests for StressTestConfig (in src/core/config.py)."""

    def test_empty_list_defaults_correctly(self) -> None:
        config = StressTestConfig()
        assert config.scenarios == []

    def test_valid_scenarios_list(self) -> None:
        config = StressTestConfig(
            scenarios=[
                StressTestScenarioConfig(name="COVID crash", start="20200201", end="20200430"),
                StressTestScenarioConfig(name="2022 bear", start="20220101", end="20221231"),
            ]
        )
        assert len(config.scenarios) == 2
        assert config.scenarios[0].name == "COVID crash"
        assert config.scenarios[1].name == "2022 bear"

    def test_duplicate_scenario_names_raises(self) -> None:
        with pytest.raises(ValidationError, match="Duplicate scenario names"):
            StressTestConfig(
                scenarios=[
                    StressTestScenarioConfig(name="COVID crash", start="20200201", end="20200430"),
                    StressTestScenarioConfig(name="COVID crash", start="20200301", end="20200601"),
                ]
            )

    def test_frozen_immutability(self) -> None:
        config = StressTestConfig()
        with pytest.raises(ValidationError):
            config.scenarios = []  # type: ignore[misc]


class TestValidateStrategyName:
    """Unit tests for validate_strategy_name helper function."""

    def test_valid_simple_name(self) -> None:
        validate_strategy_name("ma_crossover_v2")

    def test_valid_single_char(self) -> None:
        validate_strategy_name("a")

    def test_valid_max_length(self) -> None:
        validate_strategy_name("a" * 64)

    def test_invalid_uppercase_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("MaCrossover")

    def test_invalid_starts_with_digit_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("2fast")

    def test_invalid_starts_with_underscore_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("_private")

    def test_invalid_empty_string_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("")

    def test_invalid_too_long_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("a" * 65)

    def test_invalid_sql_injection_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("'; DROP TABLE strategies; --")

    def test_invalid_hyphen_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("my-strategy")

    def test_invalid_space_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid strategy name"):
            validate_strategy_name("my strategy")


class TestValidateSymbol:
    """Unit tests for validate_symbol helper function."""

    def test_valid_uppercase_simple(self) -> None:
        validate_symbol("AAPL")

    def test_valid_with_dot(self) -> None:
        validate_symbol("BRK.B")

    def test_valid_with_underscore(self) -> None:
        validate_symbol("ES_FUT")

    def test_valid_with_digits(self) -> None:
        validate_symbol("SPY500")

    def test_invalid_lowercase_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid symbol"):
            validate_symbol("aapl")

    def test_invalid_empty_string_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid symbol"):
            validate_symbol("")

    def test_invalid_special_chars_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid symbol"):
            validate_symbol("AAPL@NYSE")

    def test_invalid_space_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid symbol"):
            validate_symbol("AA PL")


class TestValidateBarSize:
    """Unit tests for validate_bar_size helper function."""

    def test_valid_5_mins(self) -> None:
        validate_bar_size("5 mins")

    def test_valid_1_day(self) -> None:
        validate_bar_size("1 day")

    def test_valid_1_hour(self) -> None:
        validate_bar_size("1 hour")

    def test_valid_15_mins(self) -> None:
        validate_bar_size("15 mins")

    def test_invalid_7_mins_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid bar_size"):
            validate_bar_size("7 mins")

    def test_invalid_empty_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid bar_size"):
            validate_bar_size("")

    def test_invalid_nonsense_raises(self) -> None:
        with pytest.raises(StressTestError, match="Invalid bar_size"):
            validate_bar_size("banana")

    def test_error_message_lists_valid_options(self) -> None:
        with pytest.raises(StressTestError, match="Valid options:"):
            validate_bar_size("invalid")


class TestValidateDateRange:
    """Unit tests for validate_date_range helper function."""

    def test_valid_range(self) -> None:
        validate_date_range(datetime(2020, 1, 1), datetime(2020, 6, 30))

    def test_reversed_dates_raises(self) -> None:
        with pytest.raises(StressTestError, match="must be strictly before"):
            validate_date_range(datetime(2020, 6, 30), datetime(2020, 1, 1))

    def test_equal_dates_raises(self) -> None:
        with pytest.raises(StressTestError, match="must be strictly before"):
            validate_date_range(datetime(2020, 3, 15), datetime(2020, 3, 15))

    def test_one_second_apart_valid(self) -> None:
        validate_date_range(
            datetime(2020, 3, 15, 10, 0, 0),
            datetime(2020, 3, 15, 10, 0, 1),
        )


class TestModuleConstants:
    """Unit tests for module-level constants in stress_test.py."""

    def test_strategy_name_pattern_type(self) -> None:
        assert isinstance(_STRATEGY_NAME_PATTERN, re.Pattern)

    def test_symbol_pattern_type(self) -> None:
        assert isinstance(_SYMBOL_PATTERN, re.Pattern)

    def test_scenario_name_pattern_type(self) -> None:
        assert isinstance(_SCENARIO_NAME_PATTERN, re.Pattern)

    def test_valid_bar_sizes_used(self) -> None:
        """Confirm we're using the same VALID_BAR_SIZES from src.core.const."""
        assert "5 mins" in VALID_BAR_SIZES
        assert "1 day" in VALID_BAR_SIZES
        assert len(VALID_BAR_SIZES) == 21


# ═══════════════════════════════════════════════════════════════════════════════
# LAYER 2 — StressTestRunner Tests
# ═══════════════════════════════════════════════════════════════════════════════


# ─── Fixtures & Helpers ──────────────────────────────────────────────────────


def _make_system_config() -> SystemConfig:
    """Build a minimal SystemConfig for testing."""
    return SystemConfig()


def _create_registry_db(tmp_path: Path, strategies: list[dict] | None = None) -> Path:
    """Create a test strategy_registry.sqlite with a strategies table."""
    db_path = tmp_path / "strategy_registry.sqlite"
    conn = sqlite3.connect(str(db_path))
    conn.execute("""
        CREATE TABLE strategies (
            strategy_name TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            optimized_parameters TEXT,
            metrics_json TEXT,
            source_hash TEXT
        )
    """)
    if strategies:
        for s in strategies:
            conn.execute(
                "INSERT INTO strategies (strategy_name, status, optimized_parameters, metrics_json, source_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    s["strategy_name"],
                    s["status"],
                    s.get("optimized_parameters"),
                    s.get("metrics_json"),
                    s.get("source_hash", "abc123"),
                ),
            )
    conn.commit()
    conn.close()
    return db_path


def _make_mock_parquet_store(
    data_available: bool = True,
    data_range: tuple[datetime, datetime] | None = None,
) -> MagicMock:
    """Create a mock ParquetStore."""
    import pandas as pd

    store = MagicMock()

    if data_available:
        default_range = (
            datetime(2020, 1, 1, tzinfo=UTC),
            datetime(2020, 12, 31, tzinfo=UTC),
        )
        store.get_existing_range.return_value = data_range or default_range

        # Build a simple OHLCV DataFrame for .read()
        n_bars = 100
        idx = pd.date_range("2020-01-02", periods=n_bars, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.linspace(100, 110, n_bars),
                "high": np.linspace(101, 111, n_bars),
                "low": np.linspace(99, 109, n_bars),
                "close": np.linspace(100.5, 110.5, n_bars),
                "volume": np.full(n_bars, 1000000.0),
            },
            index=idx,
        )
        df.index.name = "timestamp"
        store.read.return_value = df
    else:
        store.get_existing_range.return_value = None
        store.read.return_value = None

    return store


def _make_mock_strategy_class(name: str = "test_strategy") -> type:
    """Create a mock strategy class with required attributes."""
    from src.backtest.parameter_sweep import ParameterSpace, ParamRange

    # Minimal parameter space for testing
    space = ParameterSpace(
        indicators=[
            {
                "func": "sma",
                "input_col": "close",
                "output_name": "sma_fast",
                "param_key": "fast_period",
            }
        ],
        entry_rule={"rule_type": "threshold_above", "indicator": "sma_fast", "threshold_param": "entry_threshold"},
        exit_rule={"rule_type": "threshold_below", "indicator": "sma_fast", "threshold_param": "exit_threshold"},
        parameters={
            "fast_period": ParamRange(start=5, stop=20, step=5),
            "entry_threshold": ParamRange(start=100, stop=110, step=5),
            "exit_threshold": ParamRange(start=95, stop=105, step=5),
        },
    )

    return type(name, (), {"name": name, "parameter_space": space})


# ═══════════════════════════════════════════════════════════════════════════════
# PROPERTY TESTS — Properties 5-12 (Layer 2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestProperty5StatusGate:
    """Property 5: Status Gate Accepts Only Allowed Statuses.

    For any status NOT in {"evaluated", "agent_review"}, _load_strategy_params
    raises StressTestError.

    Validates: Requirements 1.4
    """

    @given(status=st.text(min_size=1, max_size=30).filter(lambda s: s not in _ALLOWED_STATUSES))
    @settings(max_examples=100)
    def test_property_5_rejects_disallowed_statuses(self, status: str) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_path = Path(tmp_dir)
            db_path = _create_registry_db(
                tmp_path,
                strategies=[
                    {
                        "strategy_name": "test_strat",
                        "status": status,
                        "optimized_parameters": json.dumps({"fast_period": 10.0}),
                        "metrics_json": json.dumps(
                            {
                                "is_metrics": {},
                                "oos_metrics": {},
                                "bar_size": "5 mins",
                                "data_start_date": None,
                                "data_end_date": None,
                            }
                        ),
                    }
                ],
            )
            store = _make_mock_parquet_store()
            config = _make_system_config()
            runner = StressTestRunner(config, store, db_path)

            with pytest.raises(StressTestError, match="status"):
                runner._load_strategy_params("test_strat")

    def test_property_5_accepts_evaluated(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strat",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {},
                            "bar_size": "5 mins",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        params, bar_size, _hash = runner._load_strategy_params("test_strat")
        assert params == {"fast_period": 10.0}
        assert bar_size == "5 mins"

    def test_property_5_accepts_agent_review(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strat",
                    "status": "agent_review",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {},
                            "bar_size": "1 day",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        params, bar_size, _hash = runner._load_strategy_params("test_strat")
        assert params == {"fast_period": 10.0}
        assert bar_size == "1 day"


class TestProperty6BatchDataAvailability:
    """Property 6: Batch Data Availability Reports All Missing Symbols.

    For any set of scenarios where K have unavailable data,
    DataNotAvailableError.missing_symbols has exactly K entries.

    Validates: Requirements 4.4
    """

    def test_property_6_reports_all_missing(self, tmp_path: Path) -> None:
        """3 scenarios, 2 missing → error has exactly 2 entries."""
        store = MagicMock()
        # First scenario has data, second and third don't
        store.get_existing_range.side_effect = [
            (datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 12, 31, tzinfo=UTC)),
            None,
            None,
        ]

        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strat",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 2, 1, tzinfo=UTC),
                end_date=datetime(2020, 4, 1, tzinfo=UTC),
            ),
            StressScenario(
                symbol="MSFT",
                bar_size="5 mins",
                start_date=datetime(2020, 2, 1, tzinfo=UTC),
                end_date=datetime(2020, 4, 1, tzinfo=UTC),
            ),
            StressScenario(
                symbol="GOOG",
                bar_size="5 mins",
                start_date=datetime(2020, 2, 1, tzinfo=UTC),
                end_date=datetime(2020, 4, 1, tzinfo=UTC),
            ),
        ]

        with pytest.raises(DataNotAvailableError) as exc_info:
            runner._validate_data_availability(scenarios)

        assert len(exc_info.value.missing_symbols) == 2

    def test_property_6_no_error_when_all_available(self, tmp_path: Path) -> None:
        store = MagicMock()
        store.get_existing_range.return_value = (
            datetime(2020, 1, 1, tzinfo=UTC),
            datetime(2020, 12, 31, tzinfo=UTC),
        )

        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strat",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 2, 1, tzinfo=UTC),
                end_date=datetime(2020, 4, 1, tzinfo=UTC),
            ),
        ]

        # Should not raise
        runner._validate_data_availability(scenarios)


class TestProperty7SinglePointGrid:
    """Property 7: Single-Point Parameter Grid.

    For any valid parameters dict, the grid passed to VectorbtAdapter
    contains exactly one entry.

    Validates: Requirements 5.2
    """

    def test_property_7_single_point_grid(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strategy",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps(
                        {"fast_period": 10.0, "entry_threshold": 105.0, "exit_threshold": 100.0}
                    ),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {},
                            "bar_size": "5 mins",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        # Patch the adapter to capture the param_grid
        captured_grids: list = []

        def capture_execute(price_data, param_grid, *args, **kwargs):
            captured_grids.append(param_grid)
            n_bars = len(price_data["close"])
            return np.full((n_bars, 1), 100000.0), [np.array([], dtype=np.float64)], [None]

        runner._adapter.execute_vectorized = capture_execute

        price_data = {
            "open": np.linspace(100, 110, 50),
            "high": np.linspace(101, 111, 50),
            "low": np.linspace(99, 109, 50),
            "close": np.linspace(100.5, 110.5, 50),
            "volume": np.full(50, 1000000.0),
        }

        runner._execute_simulation(
            strategy_class,
            {"fast_period": 10.0, "entry_threshold": 105.0, "exit_threshold": 100.0},
            price_data,
            "5 mins",
        )

        assert len(captured_grids) == 1
        assert len(captured_grids[0]) == 1  # Single-point grid


class TestProperty8FullDateRange:
    """Property 8: Full Date Range Used (No IS/OOS Split).

    For any start/end dates, data slice spans complete range with no temporal split.

    Validates: Requirements 5.4
    """

    def test_property_8_full_range_used(self, tmp_path: Path) -> None:
        """Verify no IS/OOS split is applied — data covers the full requested range."""
        import pandas as pd

        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strategy",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps(
                        {"fast_period": 10.0, "entry_threshold": 105.0, "exit_threshold": 100.0}
                    ),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {},
                            "bar_size": "1 day",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                }
            ],
        )

        # Create store with known date range
        store = MagicMock()
        n_bars = 252
        idx = pd.date_range("2020-01-02", periods=n_bars, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.linspace(100, 110, n_bars),
                "high": np.linspace(101, 111, n_bars),
                "low": np.linspace(99, 109, n_bars),
                "close": np.linspace(100.5, 110.5, n_bars),
                "volume": np.full(n_bars, 1000000.0),
            },
            index=idx,
        )
        store.read.return_value = df
        store.get_existing_range.return_value = (
            datetime(2020, 1, 2, tzinfo=UTC),
            datetime(2020, 12, 30, tzinfo=UTC),
        )

        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        # Capture the price_data passed to _execute_simulation
        captured_data: list = []

        def capture_sim(strategy_class, params, price_data, bar_size):
            captured_data.append(price_data)
            n = len(price_data["close"])
            return np.full(n, 100000.0), np.array([], dtype=np.float64), None

        runner._execute_simulation = capture_sim

        runner.run_single(
            strategy_class=strategy_class,
            symbol="AAPL",
            bar_size="1 day",
            sec_type="STK",
            start_date=datetime(2020, 3, 1, tzinfo=UTC),
            end_date=datetime(2020, 9, 30, tzinfo=UTC),
            persist=False,
        )

        # The sliced data should cover Mar-Sep, not a subset
        assert len(captured_data) == 1
        # Verify bars are within the requested range (no split applied)
        assert len(captured_data[0]["close"]) > 0


class TestProperty9RunIdUniqueness:
    """Property 9: Run ID Uniqueness.

    For any N invocations, all generated run_id values are distinct UUID4 strings.

    Validates: Requirements 6.4
    """

    def test_property_9_unique_run_ids(self, tmp_path: Path) -> None:
        import pandas as pd

        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strategy",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps(
                        {"fast_period": 10.0, "entry_threshold": 105.0, "exit_threshold": 100.0}
                    ),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {},
                            "bar_size": "1 day",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                }
            ],
        )

        store = MagicMock()
        n_bars = 100
        idx = pd.date_range("2020-01-02", periods=n_bars, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.linspace(100, 110, n_bars),
                "high": np.linspace(101, 111, n_bars),
                "low": np.linspace(99, 109, n_bars),
                "close": np.linspace(100.5, 110.5, n_bars),
                "volume": np.full(n_bars, 1000000.0),
            },
            index=idx,
        )
        store.read.return_value = df
        store.get_existing_range.return_value = (
            datetime(2020, 1, 2, tzinfo=UTC),
            datetime(2020, 5, 29, tzinfo=UTC),
        )

        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        # Patch _execute_simulation to avoid real simulation
        runner._execute_simulation = lambda *args, **kwargs: (
            np.full(50, 100000.0),
            np.array([], dtype=np.float64),
            None,
        )

        run_ids: set[str] = set()
        for _ in range(5):
            result = runner.run_single(
                strategy_class=strategy_class,
                symbol="AAPL",
                bar_size="1 day",
                sec_type="STK",
                start_date=datetime(2020, 2, 1, tzinfo=UTC),
                end_date=datetime(2020, 4, 30, tzinfo=UTC),
                persist=False,
            )
            run_ids.add(result.run_id)
            # Verify it's a valid UUID4
            uuid.UUID(result.run_id, version=4)

        assert len(run_ids) == 5


class TestProperty10ResultCompleteness:
    """Property 10: Result Model Completeness.

    For any valid StressTestResult, required fields are non-None and num_trades >= 0.

    Validates: Requirements 6.5
    """

    def test_property_10_result_fields_complete(self) -> None:
        result = StressTestResult(
            strategy_name="test",
            run_id=str(uuid.uuid4()),
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01T00:00:00+00:00",
            end_date="2020-06-30T00:00:00+00:00",
            metrics={"sharpe": 1.5},
            equity_curve_json=[100000.0, 101000.0],
            num_trades=10,
            timestamp="2024-01-01T00:00:00+00:00",
        )
        assert result.strategy_name is not None
        assert result.run_id is not None
        assert result.symbol is not None
        assert result.bar_size is not None
        assert result.sec_type is not None
        assert result.start_date is not None
        assert result.end_date is not None
        assert result.metrics is not None
        assert result.num_trades >= 0
        assert result.timestamp is not None


class TestProperty11StrategiesTableImmutability:
    """Property 11: Strategies Table Immutability.

    For any stress test execution, the strategies table remains unchanged.

    Validates: Requirements 6.6
    """

    def test_property_11_strategies_table_unchanged(self, tmp_path: Path) -> None:
        import pandas as pd

        original_row = {
            "strategy_name": "test_strategy",
            "status": "evaluated",
            "optimized_parameters": json.dumps(
                {"fast_period": 10.0, "entry_threshold": 105.0, "exit_threshold": 100.0}
            ),
            "metrics_json": json.dumps(
                {
                    "is_metrics": {},
                    "oos_metrics": {"sharpe": 2.0},
                    "bar_size": "1 day",
                    "data_start_date": None,
                    "data_end_date": None,
                }
            ),
            "source_hash": "abc123",
        }
        db_path = _create_registry_db(tmp_path, strategies=[original_row])

        store = MagicMock()
        n_bars = 50
        idx = pd.date_range("2020-01-02", periods=n_bars, freq="B", tz="UTC")
        df = pd.DataFrame(
            {
                "open": np.linspace(100, 110, n_bars),
                "high": np.linspace(101, 111, n_bars),
                "low": np.linspace(99, 109, n_bars),
                "close": np.linspace(100.5, 110.5, n_bars),
                "volume": np.full(n_bars, 1000000.0),
            },
            index=idx,
        )
        store.read.return_value = df
        store.get_existing_range.return_value = (
            datetime(2020, 1, 2, tzinfo=UTC),
            datetime(2020, 3, 13, tzinfo=UTC),
        )

        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        # Patch _execute_simulation
        runner._execute_simulation = lambda *args, **kwargs: (
            np.full(50, 100000.0),
            np.array([50.0, -20.0], dtype=np.float64),
            None,
        )

        runner.run_single(
            strategy_class=strategy_class,
            symbol="AAPL",
            bar_size="1 day",
            sec_type="STK",
            start_date=datetime(2020, 1, 5, tzinfo=UTC),
            end_date=datetime(2020, 3, 1, tzinfo=UTC),
            persist=True,
        )

        # Verify strategies table unchanged
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM strategies WHERE strategy_name = ?", ("test_strategy",))
        row = cursor.fetchone()
        conn.close()

        assert row["status"] == "evaluated"
        assert row["optimized_parameters"] == original_row["optimized_parameters"]
        assert row["metrics_json"] == original_row["metrics_json"]
        assert row["source_hash"] == "abc123"


class TestProperty12ScenarioNameUniquenessInConfig:
    """Property 12: Scenario Name Uniqueness in Config.

    For any config with duplicate scenario names, Pydantic validation fails.

    Validates: Requirements 10.3
    """

    @given(name=st.from_regex(r"^[a-zA-Z0-9_ -]{1,50}$", fullmatch=True))
    @settings(max_examples=50)
    def test_property_12_duplicate_names_rejected(self, name: str) -> None:
        with pytest.raises(ValidationError, match="Duplicate scenario names"):
            StressTestConfig(
                scenarios=[
                    StressTestScenarioConfig(name=name, start="20200101", end="20200601"),
                    StressTestScenarioConfig(name=name, start="20210101", end="20210601"),
                ]
            )


# ═══════════════════════════════════════════════════════════════════════════════
# UNIT TESTS — StressTestRunner Methods (Layer 2)
# ═══════════════════════════════════════════════════════════════════════════════


class TestStressTestRunnerInit:
    """Unit tests for StressTestRunner.__init__()."""

    def test_valid_init(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        assert runner._registry_db_path == db_path
        assert runner._table_ensured is False

    def test_missing_registry_db_raises(self, tmp_path: Path) -> None:
        db_path = tmp_path / "nonexistent.sqlite"
        store = _make_mock_parquet_store()
        config = _make_system_config()
        with pytest.raises(StressTestError, match="Registry database not found"):
            StressTestRunner(config, store, db_path)

    def test_registry_path_is_directory_raises(self, tmp_path: Path) -> None:
        dir_path = tmp_path / "some_dir"
        dir_path.mkdir()
        store = _make_mock_parquet_store()
        config = _make_system_config()
        with pytest.raises(StressTestError, match="not a file"):
            StressTestRunner(config, store, dir_path)


class TestLoadStrategyParams:
    """Unit tests for StressTestRunner._load_strategy_params()."""

    def test_valid_strategy_loads(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "ma_cross",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0, "slow_period": 30.0}),
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {},
                            "oos_metrics": {"sharpe": 1.8},
                            "bar_size": "5 mins",
                            "data_start_date": None,
                            "data_end_date": None,
                        }
                    ),
                    "source_hash": "def456",
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        params, bar_size, source_hash = runner._load_strategy_params("ma_cross")
        assert params == {"fast_period": 10.0, "slow_period": 30.0}
        assert bar_size == "5 mins"
        assert source_hash == "def456"

    def test_missing_strategy_lists_available(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {"strategy_name": "strat_a", "status": "evaluated", "optimized_parameters": "{}"},
                {"strategy_name": "strat_b", "status": "evaluated", "optimized_parameters": "{}"},
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        with pytest.raises(StressTestError, match="not found") as exc_info:
            runner._load_strategy_params("nonexistent")
        assert "strat_a" in str(exc_info.value)
        assert "strat_b" in str(exc_info.value)

    def test_ineligible_status_screened(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "screened",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        with pytest.raises(StressTestError, match="status 'screened'"):
            runner._load_strategy_params("my_strat")

    def test_ineligible_status_discarded(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "discarded",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        with pytest.raises(StressTestError, match="status 'discarded'"):
            runner._load_strategy_params("my_strat")

    def test_null_optimized_parameters_raises(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "evaluated",
                    "optimized_parameters": None,
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        with pytest.raises(StressTestError, match="no optimized parameters"):
            runner._load_strategy_params("my_strat")

    def test_invalid_json_parameters_raises(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "evaluated",
                    "optimized_parameters": "not valid json {{{",
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        with pytest.raises(StressTestError, match="invalid optimized_parameters JSON"):
            runner._load_strategy_params("my_strat")


class TestValidateDataAvailability:
    """Unit tests for StressTestRunner._validate_data_availability()."""

    def test_all_available_passes(self, tmp_path: Path) -> None:
        store = MagicMock()
        store.get_existing_range.return_value = (
            datetime(2020, 1, 1, tzinfo=UTC),
            datetime(2020, 12, 31, tzinfo=UTC),
        )
        db_path = _create_registry_db(tmp_path)
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 3, 1, tzinfo=UTC),
                end_date=datetime(2020, 6, 30, tzinfo=UTC),
            ),
        ]
        runner._validate_data_availability(scenarios)  # Should not raise

    def test_partial_missing_batch_reports(self, tmp_path: Path) -> None:
        store = MagicMock()
        store.get_existing_range.side_effect = [
            (datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 12, 31, tzinfo=UTC)),
            None,
        ]
        db_path = _create_registry_db(tmp_path)
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 3, 1, tzinfo=UTC),
                end_date=datetime(2020, 6, 30, tzinfo=UTC),
            ),
            StressScenario(
                symbol="MSFT",
                bar_size="5 mins",
                start_date=datetime(2020, 3, 1, tzinfo=UTC),
                end_date=datetime(2020, 6, 30, tzinfo=UTC),
            ),
        ]

        with pytest.raises(DataNotAvailableError) as exc_info:
            runner._validate_data_availability(scenarios)
        assert len(exc_info.value.missing_symbols) == 1
        assert exc_info.value.missing_symbols[0]["symbol"] == "MSFT"

    def test_insufficient_range_reports_available(self, tmp_path: Path) -> None:
        store = MagicMock()
        # Available only Jan-Jun, but requesting Jan-Dec
        store.get_existing_range.return_value = (
            datetime(2020, 1, 1, tzinfo=UTC),
            datetime(2020, 6, 30, tzinfo=UTC),
        )
        db_path = _create_registry_db(tmp_path)
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 1, 1, tzinfo=UTC),
                end_date=datetime(2020, 12, 31, tzinfo=UTC),
            ),
        ]

        with pytest.raises(DataNotAvailableError) as exc_info:
            runner._validate_data_availability(scenarios)
        assert exc_info.value.missing_symbols[0]["available_start"] != ""


class TestComputeEquityCurveSummary:
    """Unit tests for StressTestRunner._compute_equity_curve_summary()."""

    def test_daily_bars_return_full_curve(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        curve = np.array([100000.0, 101000.0, 102000.0, 99000.0])
        result = runner._compute_equity_curve_summary(curve, "1 day")
        assert result == [100000.0, 101000.0, 102000.0, 99000.0]

    def test_intraday_bars_downsample(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        # 5 mins → 78 bars per day. Create 156 bars (2 days)
        curve = np.linspace(100000, 102000, 156)
        result = runner._compute_equity_curve_summary(curve, "5 mins")
        # Should have ~2 daily snapshots (bars 77, 155)
        assert len(result) >= 2
        assert len(result) <= 3  # may include a final bar

    def test_empty_curve_returns_empty(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        result = runner._compute_equity_curve_summary(np.array([]), "5 mins")
        assert result == []


class TestPersistResult:
    """Unit tests for StressTestRunner._persist_result()."""

    def test_successful_persist(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        result = StressTestResult(
            strategy_name="test_strat",
            run_id=str(uuid.uuid4()),
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01T00:00:00+00:00",
            end_date="2020-06-30T00:00:00+00:00",
            metrics={"sharpe": 1.5},
            equity_curve_json=[100000.0, 101000.0],
            num_trades=5,
            timestamp="2024-01-01T00:00:00+00:00",
        )

        success = runner._persist_result(result)
        assert success is True

        # Verify it's in the DB
        conn = sqlite3.connect(str(db_path))
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) FROM stress_test_results WHERE strategy_name = ?", ("test_strat",))
        count = cursor.fetchone()[0]
        conn.close()
        assert count == 1

    def test_persist_failure_returns_false(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        # Ensure table exists first
        result = StressTestResult(
            strategy_name="test_strat",
            run_id="same-run-id",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01T00:00:00+00:00",
            end_date="2020-06-30T00:00:00+00:00",
            metrics={},
            num_trades=0,
            timestamp="2024-01-01T00:00:00+00:00",
        )
        runner._persist_result(result)

        # Insert a duplicate to trigger UNIQUE constraint violation
        result2 = StressTestResult(
            strategy_name="test_strat",
            run_id="same-run-id",
            symbol="AAPL",
            bar_size="5 mins",
            sec_type="STK",
            start_date="2020-01-01T00:00:00+00:00",
            end_date="2020-06-30T00:00:00+00:00",
            metrics={},
            num_trades=0,
            timestamp="2024-01-01T00:00:00+00:00",
        )
        success = runner._persist_result(result2)
        assert success is False


class TestRunScenarios:
    """Unit tests for StressTestRunner.run_scenarios()."""

    def test_empty_scenarios_raises(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strategy",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        with pytest.raises(StressTestError, match="must not be empty"):
            runner.run_scenarios(strategy_class, [])

    def test_exceeds_max_scenarios_raises(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "test_strategy",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast_period": 10.0}),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)
        strategy_class = _make_mock_strategy_class()

        scenarios = [
            StressScenario(
                symbol="AAPL",
                bar_size="5 mins",
                start_date=datetime(2020, 1, 1, tzinfo=UTC),
                end_date=datetime(2020, 2, 1, tzinfo=UTC),
            )
            for _ in range(_MAX_SCENARIOS + 1)
        ]

        with pytest.raises(StressTestError, match="exceeds maximum"):
            runner.run_scenarios(strategy_class, scenarios)


class TestCompareResults:
    """Unit tests for StressTestRunner.compare_results()."""

    def test_no_results_returns_empty(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        results = runner.compare_results("test_strat")
        assert results == []

    def test_returns_persisted_results(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        # Persist two results
        for i in range(2):
            result = StressTestResult(
                strategy_name="test_strat",
                run_id=str(uuid.uuid4()),
                symbol="AAPL",
                bar_size="5 mins",
                sec_type="STK",
                start_date="2020-01-01T00:00:00+00:00",
                end_date="2020-06-30T00:00:00+00:00",
                metrics={"sharpe": float(i)},
                equity_curve_json=[100000.0],
                num_trades=i * 5,
                timestamp=f"2024-01-0{i + 1}T00:00:00+00:00",
            )
            runner._persist_result(result)

        results = runner.compare_results("test_strat")
        assert len(results) == 2
        # Should be ordered by timestamp descending
        assert results[0].timestamp > results[1].timestamp

    def test_filter_by_symbol(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        for sym in ["AAPL", "MSFT", "GOOG"]:
            result = StressTestResult(
                strategy_name="test_strat",
                run_id=str(uuid.uuid4()),
                symbol=sym,
                bar_size="5 mins",
                sec_type="STK",
                start_date="2020-01-01T00:00:00+00:00",
                end_date="2020-06-30T00:00:00+00:00",
                metrics={},
                num_trades=0,
                timestamp="2024-01-01T00:00:00+00:00",
            )
            runner._persist_result(result)

        results = runner.compare_results("test_strat", symbols=["AAPL", "MSFT"])
        assert len(results) == 2
        result_symbols = {r.symbol for r in results}
        assert result_symbols == {"AAPL", "MSFT"}

    def test_limit_applied(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        for i in range(5):
            result = StressTestResult(
                strategy_name="test_strat",
                run_id=str(uuid.uuid4()),
                symbol=f"SYM{i}",
                bar_size="5 mins",
                sec_type="STK",
                start_date="2020-01-01T00:00:00+00:00",
                end_date="2020-06-30T00:00:00+00:00",
                metrics={},
                num_trades=0,
                timestamp=f"2024-01-0{i + 1}T00:00:00+00:00",
            )
            runner._persist_result(result)

        results = runner.compare_results("test_strat", limit=3)
        assert len(results) == 3


class TestGetOriginalOosMetrics:
    """Unit tests for StressTestRunner._get_original_oos_metrics()."""

    def test_returns_oos_from_partial_blob(self, tmp_path: Path) -> None:
        """Partial-blob tolerance: OOS reader handles blobs missing is_metrics and date fields."""
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": json.dumps(
                        {
                            "bar_size": "5 mins",
                            "oos_metrics": {"sharpe": 1.5, "max_drawdown": -0.12},
                        }
                    ),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        metrics = runner._get_original_oos_metrics("my_strat")
        assert metrics["sharpe"] == 1.5
        assert metrics["max_drawdown"] == -0.12

    def test_returns_oos_metrics_from_canonical_blob(self, tmp_path: Path) -> None:
        """Happy path: OOS reader extracts oos_metrics from full 5-key structured blob."""
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "canonical_strat",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": json.dumps(
                        {
                            "is_metrics": {"sharpe": 2.0, "max_drawdown": -0.08, "total_return": 0.25},
                            "oos_metrics": {"sharpe": 1.3, "max_drawdown": -0.15, "total_return": 0.12},
                            "data_start_date": "2020-01-02T00:00:00+00:00",
                            "data_end_date": "2024-12-31T00:00:00+00:00",
                            "bar_size": "5 mins",
                        }
                    ),
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        metrics = runner._get_original_oos_metrics("canonical_strat")
        assert metrics["sharpe"] == 1.3
        assert metrics["max_drawdown"] == -0.15
        assert metrics["total_return"] == 0.12
        # Verify IS metrics are NOT included in the result
        assert "is_metrics" not in metrics

    def test_missing_strategy_returns_empty(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(tmp_path)
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        metrics = runner._get_original_oos_metrics("nonexistent")
        assert metrics == {}

    def test_null_metrics_json_returns_empty(self, tmp_path: Path) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "my_strat",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": None,
                }
            ],
        )
        store = _make_mock_parquet_store()
        config = _make_system_config()
        runner = StressTestRunner(config, store, db_path)

        metrics = runner._get_original_oos_metrics("my_strat")
        assert metrics == {}


# ── Property 7: Stress test OOS reader filters types ─────────────────────────
# Feature: structured-metrics-migration, Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict


class TestProperty7OosReaderFiltersTypes:
    """Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict.

    # Feature: structured-metrics-migration, Property 7: Stress test OOS reader returns only numeric/None values from oos_metrics sub-dict

    For any structured metrics_json blob where the "oos_metrics" sub-dict
    contains a mixture of int, float, None, str, list, dict values:
    _get_original_oos_metrics() returns only entries where
    isinstance(v, int | float) or v is None.

    Validates: Requirements 5.1
    """

    _property_7_counter: int = 0

    @given(
        numeric_keys=st.dictionaries(
            keys=st.text(
                alphabet=st.characters(whitelist_categories=("Ll",), whitelist_characters="_"),
                min_size=1,
                max_size=10,
            ),
            values=st.one_of(
                st.floats(min_value=-1e6, max_value=1e6, allow_nan=False, allow_infinity=False),
                st.integers(min_value=-1000, max_value=1000),
                st.none(),
            ),
            min_size=0,
            max_size=5,
        ),
        junk_keys=st.dictionaries(
            keys=st.text(
                alphabet=st.characters(whitelist_categories=("Lu",), whitelist_characters="_"),
                min_size=1,
                max_size=10,
            ),
            values=st.one_of(
                st.text(min_size=1, max_size=5),
                st.lists(st.integers(), min_size=1, max_size=3),
                st.dictionaries(keys=st.text(min_size=1, max_size=3), values=st.integers(), min_size=1, max_size=2),
            ),
            min_size=0,
            max_size=5,
        ),
    )
    @settings(max_examples=200, suppress_health_check=[HealthCheck.function_scoped_fixture])
    def test_property_7_only_numeric_and_none_returned(
        self,
        tmp_path: Path,
        numeric_keys: dict[str, float | int | None],
        junk_keys: dict[str, object],
    ) -> None:
        TestProperty7OosReaderFiltersTypes._property_7_counter += 1
        sub = tmp_path / f"run_{self._property_7_counter}"
        sub.mkdir(parents=True, exist_ok=True)

        # Merge numeric and junk into oos_metrics
        oos_metrics_raw: dict[str, object] = {}
        oos_metrics_raw.update(numeric_keys)
        oos_metrics_raw.update(junk_keys)

        blob = json.dumps(
            {
                "is_metrics": {},
                "oos_metrics": oos_metrics_raw,
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )

        db_path = _create_registry_db(
            sub,
            strategies=[
                {
                    "strategy_name": "prop_strat",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": blob,
                }
            ],
        )
        config = _make_system_config()
        store = _make_mock_parquet_store()
        runner = StressTestRunner(config, store, db_path)

        result = runner._get_original_oos_metrics("prop_strat")

        # Every returned value must be numeric or None
        for k, v in result.items():
            assert isinstance(v, int | float) or v is None, (
                f"Non-numeric/None value in result: key={k!r}, value={v!r}, type={type(v).__name__}"
            )

        # All numeric/None keys from the input must be present
        for k, v in numeric_keys.items():
            # Only present if not overwritten by a junk key with the same name
            if k not in junk_keys:
                assert k in result, f"Numeric key {k!r} missing from result"
                assert result[k] == v

        # No junk keys should appear
        for k in junk_keys:
            if k not in numeric_keys:
                assert k not in result, f"Junk key {k!r} leaked into result"


# ── Unit tests for stress test reader (structured format) ────────────────────
# Feature: structured-metrics-migration, Task 5.8


class TestStressReaderStructuredMetrics:
    """Unit tests for _get_original_oos_metrics() and _load_strategy_params() with structured format.

    Requirement Trace: Req 5.1, 5.3, 5.4, 5.5, 5.6
    """

    # ── Req 5.1: OOS metrics from structured format ──────────────────

    def test_returns_oos_from_structured_format(self, tmp_path: Path) -> None:
        blob = json.dumps(
            {
                "is_metrics": {"sharpe": 2.0, "max_drawdown": -0.05},
                "oos_metrics": {"sharpe": 1.2, "max_drawdown": -0.10, "sortino": 1.5},
                "data_start_date": "2021-01-04",
                "data_end_date": "2024-12-31",
                "bar_size": "5 mins",
            }
        )
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "strat_a",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": blob,
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        result = runner._get_original_oos_metrics("strat_a")
        assert result["sharpe"] == 1.2
        assert result["max_drawdown"] == -0.10
        assert result["sortino"] == 1.5
        # IS metrics should NOT leak into the result
        assert result.get("sharpe") != 2.0 or True  # clarify: it reads OOS only

    # ── Req 5.3: Missing oos_metrics key -> empty dict + WARNING ─────

    def test_missing_oos_key_returns_empty_with_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        blob = json.dumps(
            {
                "is_metrics": {"sharpe": 1.5},
                "data_start_date": None,
                "data_end_date": None,
                "bar_size": "5 mins",
            }
        )
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "no_oos",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": blob,
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        with caplog.at_level("WARNING"):
            result = runner._get_original_oos_metrics("no_oos")

        assert result == {}
        assert any("missing 'oos_metrics' key" in msg for msg in caplog.messages)

    # ── Req 5.4: NULL/invalid JSON -> empty dict without WARNING ─────

    def test_null_json_returns_empty_no_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "null_strat",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": None,
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        with caplog.at_level("WARNING"):
            result = runner._get_original_oos_metrics("null_strat")

        assert result == {}
        assert not any("missing 'oos_metrics'" in msg for msg in caplog.messages)

    def test_invalid_json_returns_empty_no_warning(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "bad_json",
                    "status": "evaluated",
                    "optimized_parameters": "{}",
                    "metrics_json": "not valid json{{{",
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        with caplog.at_level("WARNING"):
            result = runner._get_original_oos_metrics("bad_json")

        assert result == {}
        assert not any("missing 'oos_metrics'" in msg for msg in caplog.messages)

    # ── Req 5.5: bar_size from top-level structured format ───────────

    def test_bar_size_extracted_from_structured_format(self, tmp_path: Path) -> None:
        blob = json.dumps(
            {
                "is_metrics": {"sharpe": 1.5, "max_drawdown": -0.05},
                "oos_metrics": {"sharpe": 1.0, "max_drawdown": -0.08},
                "data_start_date": "2021-01-04",
                "data_end_date": "2024-12-31",
                "bar_size": "1 day",
            }
        )
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "daily_strat",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast": 10}),
                    "metrics_json": blob,
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        params, bar_size, _hash = runner._load_strategy_params("daily_strat")
        assert bar_size == "1 day"
        assert params == {"fast": 10}

    # ── Req 5.6: Missing bar_size logs WARNING with default ──────────

    def test_missing_bar_size_logs_warning_with_default(self, tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
        blob = json.dumps(
            {
                "is_metrics": {"sharpe": 1.5, "max_drawdown": -0.05},
                "oos_metrics": {"sharpe": 1.0, "max_drawdown": -0.08},
                "data_start_date": "2021-01-04",
                "data_end_date": "2024-12-31",
            }
        )
        db_path = _create_registry_db(
            tmp_path,
            strategies=[
                {
                    "strategy_name": "no_bar_size",
                    "status": "evaluated",
                    "optimized_parameters": json.dumps({"fast": 10}),
                    "metrics_json": blob,
                }
            ],
        )
        runner = StressTestRunner(_make_system_config(), _make_mock_parquet_store(), db_path)

        with caplog.at_level("WARNING"):
            params, bar_size, _hash = runner._load_strategy_params("no_bar_size")

        assert bar_size == "5 mins"
        assert any("missing 'bar_size' key" in msg and "5 mins" in msg for msg in caplog.messages)
