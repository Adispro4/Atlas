"""Additional unit tests for src/core/errors.py — coverage improvement.

Targets untested exception classes and ErrorPolicy dataclass to raise
errors.py coverage from 70% toward 100%.

B-017 partial: errors.py coverage gap.
"""

from __future__ import annotations

import pytest

from src.core.errors import (
    IBKR_ERROR_POLICIES,
    AdhocBacktestError,
    ConfigurationError,
    CorrelationError,
    DataNotAvailableError,
    ErrorPolicy,
    EvaluationError,
    MonteCarloError,
    ReportingError,
    SimulationError,
    StressTestError,
    SweepConfigurationError,
    SweepExecutionError,
    TradeAnalysisError,
    WalkForwardError,
)


# ── ErrorPolicy dataclass ─────────────────────────────────────────────────────


class TestErrorPolicy:
    """Tests for the ErrorPolicy frozen dataclass."""

    def test_default_values(self) -> None:
        policy = ErrorPolicy(severity="fatal")
        assert policy.severity == "fatal"
        assert policy.max_retries == 0
        assert policy.backoff_seconds == 0.0
        assert policy.action == "log"
        assert policy.alert_level == "INFO"

    def test_custom_values(self) -> None:
        policy = ErrorPolicy(
            severity="transient",
            max_retries=3,
            backoff_seconds=30.0,
            action="retry",
            alert_level="WARNING",
        )
        assert policy.severity == "transient"
        assert policy.max_retries == 3
        assert policy.backoff_seconds == 30.0
        assert policy.action == "retry"
        assert policy.alert_level == "WARNING"

    def test_frozen_immutable(self) -> None:
        policy = ErrorPolicy(severity="informational")
        with pytest.raises(AttributeError):
            policy.severity = "fatal"  # type: ignore[misc]

    def test_equality(self) -> None:
        a = ErrorPolicy(severity="fatal", max_retries=1, action="raise")
        b = ErrorPolicy(severity="fatal", max_retries=1, action="raise")
        assert a == b

    def test_inequality(self) -> None:
        a = ErrorPolicy(severity="fatal", action="raise")
        b = ErrorPolicy(severity="transient", action="retry")
        assert a != b

    @pytest.mark.parametrize("severity", ["fatal", "transient", "informational"])
    def test_valid_severity_literals(self, severity: str) -> None:
        policy = ErrorPolicy(severity=severity)
        assert policy.severity == severity

    def test_halt_action(self) -> None:
        policy = ErrorPolicy(severity="fatal", action="halt", alert_level="CRITICAL")
        assert policy.action == "halt"
        assert policy.alert_level == "CRITICAL"

    def test_truncate_and_resubmit_action(self) -> None:
        policy = ErrorPolicy(severity="transient", action="truncate_and_resubmit")
        assert policy.action == "truncate_and_resubmit"


# ── IBKR_ERROR_POLICIES dict ─────────────────────────────────────────────────


class TestIBKRErrorPolicies:
    """Tests for the IBKR_ERROR_POLICIES structured dict."""

    def test_is_dict(self) -> None:
        assert isinstance(IBKR_ERROR_POLICIES, dict)

    def test_all_values_are_error_policy(self) -> None:
        for code, policy in IBKR_ERROR_POLICIES.items():
            assert isinstance(policy, ErrorPolicy), f"Code {code} is not ErrorPolicy"

    def test_all_keys_are_ints(self) -> None:
        for code in IBKR_ERROR_POLICIES:
            assert isinstance(code, int)

    def test_execution_codes_present(self) -> None:
        exec_codes = {110, 201, 202, 203, 399, 404, 434, 10147}
        for code in exec_codes:
            assert code in IBKR_ERROR_POLICIES, f"Missing execution code {code}"

    def test_data_codes_present(self) -> None:
        data_codes = {162, 321, 326, 354, 366, 2104, 2106, 2158}
        for code in data_codes:
            assert code in IBKR_ERROR_POLICIES, f"Missing data code {code}"

    def test_connection_code_502(self) -> None:
        policy = IBKR_ERROR_POLICIES[502]
        assert policy.severity == "fatal"
        assert policy.action == "raise"

    def test_halt_code_10147(self) -> None:
        policy = IBKR_ERROR_POLICIES[10147]
        assert policy.severity == "fatal"
        assert policy.action == "halt"

    def test_truncate_code_434(self) -> None:
        policy = IBKR_ERROR_POLICIES[434]
        assert policy.severity == "transient"
        assert policy.action == "truncate_and_resubmit"

    def test_retry_code_162(self) -> None:
        policy = IBKR_ERROR_POLICIES[162]
        assert policy.max_retries == 1
        assert policy.backoff_seconds == 60.0


# ── CorrelationError ──────────────────────────────────────────────────────────


class TestCorrelationError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(CorrelationError, Exception)

    def test_stores_message(self) -> None:
        err = CorrelationError("empty equity curve")
        assert err.message == "empty equity curve"

    def test_str_equals_message(self) -> None:
        err = CorrelationError("invalid compare_statuses")
        assert str(err) == "invalid compare_statuses"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(CorrelationError, match="strategies table"):
            raise CorrelationError("strategies table inaccessible")

    def test_empty_message(self) -> None:
        err = CorrelationError("")
        assert err.message == ""


# ── ReportingError ────────────────────────────────────────────────────────────


class TestReportingError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(ReportingError, Exception)

    def test_stores_message(self) -> None:
        err = ReportingError("missing metadata field")
        assert err.message == "missing metadata field"

    def test_str_equals_message(self) -> None:
        err = ReportingError("unsafe char in path")
        assert str(err) == "unsafe char in path"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(ReportingError, match="invalid"):
            raise ReportingError("invalid report inputs")


# ── SimulationError ───────────────────────────────────────────────────────────


class TestSimulationError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(SimulationError, Exception)

    def test_stores_message(self) -> None:
        err = SimulationError("non-monotonic index")
        assert err.message == "non-monotonic index"

    def test_str_equals_message(self) -> None:
        err = SimulationError("all symbols excluded")
        assert str(err) == "all symbols excluded"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(SimulationError, match="zero"):
            raise SimulationError("zero/negative prices")


# ── SweepConfigurationError ──────────────────────────────────────────────────


class TestSweepConfigurationError:
    def test_is_subclass_of_configuration_error(self) -> None:
        assert issubclass(SweepConfigurationError, ConfigurationError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(SweepConfigurationError, Exception)

    def test_stores_message(self) -> None:
        err = SweepConfigurationError("invalid grid definition")
        assert err.message == "invalid grid definition"

    def test_str_equals_message(self) -> None:
        err = SweepConfigurationError("weight violation")
        assert str(err) == "weight violation"

    def test_caught_as_configuration_error(self) -> None:
        with pytest.raises(ConfigurationError):
            raise SweepConfigurationError("yaml parse error")


# ── SweepExecutionError ──────────────────────────────────────────────────────


class TestSweepExecutionError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(SweepExecutionError, Exception)

    def test_stores_message(self) -> None:
        err = SweepExecutionError("memory budget exceeded")
        assert err.message == "memory budget exceeded"

    def test_str_equals_message(self) -> None:
        err = SweepExecutionError("simulation failure")
        assert str(err) == "simulation failure"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(SweepExecutionError, match="exceeded"):
            raise SweepExecutionError("memory budget exceeded")


# ── StressTestError ───────────────────────────────────────────────────────────


class TestStressTestError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(StressTestError, Exception)

    def test_stores_message(self) -> None:
        err = StressTestError("strategy not found in Registry DB")
        assert err.message == "strategy not found in Registry DB"

    def test_str_equals_message(self) -> None:
        err = StressTestError("ineligible status")
        assert str(err) == "ineligible status"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(StressTestError, match="empty scenario"):
            raise StressTestError("empty scenario list")


# ── DataNotAvailableError ─────────────────────────────────────────────────────


class TestDataNotAvailableError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(DataNotAvailableError, Exception)

    def test_stores_message_and_symbols(self) -> None:
        missing = [
            {
                "symbol": "AAPL",
                "bar_size": "5 mins",
                "requested_start": "2020-01-01",
                "requested_end": "2024-01-01",
                "available_start": None,
                "available_end": None,
                "download_command": "research.py download AAPL",
            }
        ]
        err = DataNotAvailableError("data unavailable", missing)
        assert err.message == "data unavailable"
        assert err.missing_symbols == missing

    def test_str_with_single_missing_no_available(self) -> None:
        missing = [
            {
                "symbol": "AAPL",
                "bar_size": "5 mins",
                "requested_start": "2020-01-01",
                "requested_end": "2024-01-01",
                "available_start": None,
                "available_end": None,
                "download_command": "research.py download AAPL",
            }
        ]
        err = DataNotAvailableError("missing data", missing)
        rendered = str(err)
        assert "missing data" in rendered
        assert "AAPL" in rendered
        assert "fix:" in rendered

    def test_str_with_available_range(self) -> None:
        missing = [
            {
                "symbol": "MSFT",
                "bar_size": "1 day",
                "requested_start": "2019-01-01",
                "requested_end": "2024-01-01",
                "available_start": "2020-06-01",
                "available_end": "2024-01-01",
                "download_command": "research.py download MSFT",
            }
        ]
        err = DataNotAvailableError("partial data", missing)
        rendered = str(err)
        assert "available:" in rendered
        assert "2020-06-01" in rendered

    def test_str_with_multiple_missing(self) -> None:
        missing = [
            {
                "symbol": "AAPL",
                "bar_size": "5 mins",
                "requested_start": "2020-01-01",
                "requested_end": "2024-01-01",
                "available_start": None,
                "available_end": None,
                "download_command": "download AAPL",
            },
            {
                "symbol": "GOOG",
                "bar_size": "5 mins",
                "requested_start": "2020-01-01",
                "requested_end": "2024-01-01",
                "available_start": None,
                "available_end": None,
                "download_command": "download GOOG",
            },
        ]
        err = DataNotAvailableError("2 symbols missing", missing)
        rendered = str(err)
        assert "AAPL" in rendered
        assert "GOOG" in rendered

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(DataNotAvailableError, match="unavailable"):
            raise DataNotAvailableError("data unavailable", [])


# ── EvaluationError ───────────────────────────────────────────────────────────


class TestEvaluationError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(EvaluationError, Exception)

    def test_stores_message_only(self) -> None:
        err = EvaluationError("registry DB unreachable")
        assert err.message == "registry DB unreachable"
        assert err.available_metrics is None
        assert err.missing_metrics is None
        assert err.strategy_name is None
        assert err.metrics_timestamp is None

    def test_str_simple_message(self) -> None:
        err = EvaluationError("DB unreachable")
        assert str(err) == "DB unreachable"

    def test_stores_all_structured_fields(self) -> None:
        err = EvaluationError(
            "insufficient metrics",
            available_metrics={"sharpe": 1.2},
            missing_metrics=["calmar", "max_drawdown"],
            strategy_name="test_strat",
            metrics_timestamp="2024-01-01T00:00:00",
        )
        assert err.available_metrics == {"sharpe": 1.2}
        assert err.missing_metrics == ["calmar", "max_drawdown"]
        assert err.strategy_name == "test_strat"
        assert err.metrics_timestamp == "2024-01-01T00:00:00"

    def test_str_with_strategy_and_missing(self) -> None:
        err = EvaluationError(
            "insufficient metrics",
            strategy_name="my_strat",
            missing_metrics=["calmar"],
        )
        rendered = str(err)
        assert "insufficient metrics" in rendered
        assert "strategy=my_strat" in rendered
        assert "missing=" in rendered

    def test_str_with_strategy_no_missing(self) -> None:
        err = EvaluationError("error", strategy_name="s1")
        rendered = str(err)
        assert "strategy=s1" in rendered
        assert "missing=" not in rendered

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(EvaluationError, match="insufficient"):
            raise EvaluationError("insufficient metrics")


# ── AdhocBacktestError ────────────────────────────────────────────────────────


class TestAdhocBacktestError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(AdhocBacktestError, Exception)

    def test_stores_message(self) -> None:
        err = AdhocBacktestError("YAML parsing error")
        assert err.message == "YAML parsing error"

    def test_str_equals_message(self) -> None:
        err = AdhocBacktestError("unknown indicator function")
        assert str(err) == "unknown indicator function"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(AdhocBacktestError, match="unsafe YAML"):
            raise AdhocBacktestError("unsafe YAML tags detected")


# ── MonteCarloError ───────────────────────────────────────────────────────────


class TestMonteCarloError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(MonteCarloError, Exception)

    def test_stores_message(self) -> None:
        err = MonteCarloError("strategy not found")
        assert err.message == "strategy not found"

    def test_str_equals_message(self) -> None:
        err = MonteCarloError("trade data regeneration failed")
        assert str(err) == "trade data regeneration failed"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(MonteCarloError, match="invalid"):
            raise MonteCarloError("invalid strategy name")


# ── TradeAnalysisError ────────────────────────────────────────────────────────


class TestTradeAnalysisError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(TradeAnalysisError, Exception)

    def test_stores_message(self) -> None:
        err = TradeAnalysisError("invalid trade data")
        assert err.message == "invalid trade data"

    def test_str_equals_message(self) -> None:
        err = TradeAnalysisError("CSV parsing error")
        assert str(err) == "CSV parsing error"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(TradeAnalysisError, match="indicator"):
            raise TradeAnalysisError("indicator configuration error")


# ── WalkForwardError ──────────────────────────────────────────────────────────


class TestWalkForwardError:
    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(WalkForwardError, Exception)

    def test_stores_message(self) -> None:
        err = WalkForwardError("all windows failed")
        assert err.message == "all windows failed"

    def test_str_equals_message(self) -> None:
        err = WalkForwardError("WFA orchestration error")
        assert str(err) == "WFA orchestration error"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(WalkForwardError, match="zero windows"):
            raise WalkForwardError("zero windows completed")
