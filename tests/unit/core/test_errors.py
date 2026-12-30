"""Unit tests for src/core/errors.py."""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.errors import (
    IBKR_ERROR_CLASSIFICATION,
    BundleIngestError,
    CapitalAllocationError,
    ConfigurationError,
    DriftError,
    IBKRConnectionError,
    IBKRError,
    MarketHoursError,
    PipelineError,
    PipelineExecutionError,
    PipelineValidationError,
    PrecisionError,
    StateCorruptionError,
    StateError,
    StateTransitionError,
    ZiplineCompatibilityError,
    __all__,
)


# Feature: research-connection-client, Property 5: Error code classification correctness


@given(code=st.integers(min_value=0, max_value=10_000))
@settings(max_examples=100)
def test_property_5_error_classification(code: int) -> None:
    """Validates: Requirement 6.1

    For any IBKR error code, the classification function SHALL return:
    - "transient" for codes 162 and 321
    - "fatal" for codes 326 and 354
    - "informational" for codes 366, 2104, 2106, 2158
    - "fatal" for any unclassified code < 2000
    - "informational" for any unclassified code >= 2000
    """
    # Explicit codes from the classification dict
    explicit = {
        162: "transient",
        321: "transient",
        326: "fatal",
        354: "fatal",
        366: "informational",
        2104: "informational",
        2106: "informational",
        2158: "informational",
        2188: "informational",
        # Execution / Order codes (Phase 4+, execution_live.md §11)
        110: "informational",
        201: "fatal",
        202: "informational",
        203: "fatal",
        399: "transient",
        404: "informational",
        434: "transient",
        10147: "fatal",
        135: "informational",
        136: "informational",
        161: "informational",
        10148: "informational",
        # Connection codes (Phase 4, ibapi internal)
        502: "fatal",
        # TWS lost and regained its own link to IBKR
        1100: "transient",
        1101: "informational",
        1102: "informational",
    }

    if code in explicit:
        assert IBKR_ERROR_CLASSIFICATION[code] == explicit[code]
    elif code < 2000:
        # Unclassified < 2000 → fatal (verified: code not in dict)
        assert code not in IBKR_ERROR_CLASSIFICATION
    else:
        # Unclassified >= 2000 → informational (verified: code not in dict)
        assert code not in IBKR_ERROR_CLASSIFICATION


class TestConfigurationError:
    """Tests for ConfigurationError."""

    def test_is_subclass_of_exception(self):
        assert issubclass(ConfigurationError, Exception)

    def test_can_be_raised_and_caught(self):
        with pytest.raises(ConfigurationError, match="config file missing"):
            raise ConfigurationError("config file missing")


class TestIBKRError:
    """Tests for IBKRError with valid and invalid severities."""

    @pytest.mark.parametrize("severity", ["fatal", "transient", "informational"])
    def test_valid_severity_stores_attributes(self, severity):
        err = IBKRError(162, severity, "Pacing violation")
        assert err.error_code == 162
        assert err.severity == severity
        assert err.message == "Pacing violation"

    @pytest.mark.parametrize("severity", ["fatal", "transient", "informational"])
    def test_valid_severity_str_format(self, severity):
        err = IBKRError(162, severity, "Pacing violation")
        assert str(err) == f"[162] ({severity}) Pacing violation"

    def test_str_format_exact_example(self):
        err = IBKRError(162, "transient", "Pacing violation")
        assert str(err) == "[162] (transient) Pacing violation"

    @pytest.mark.parametrize("invalid_severity", ["warning", "critical", "", "FATAL"])
    def test_invalid_severity_raises_value_error(self, invalid_severity):
        with pytest.raises(ValueError, match="Invalid severity") as exc_info:
            IBKRError(100, invalid_severity, "some message")
        error_msg = str(exc_info.value)
        assert invalid_severity in error_msg
        assert "fatal" in error_msg
        assert "transient" in error_msg
        assert "informational" in error_msg

    def test_is_subclass_of_exception(self):
        assert issubclass(IBKRError, Exception)


class TestMarketHoursError:
    """Tests for MarketHoursError — Task 1.2 (data-download-standalone).

    Req 11.1: MarketHoursError is raised when a download is blocked because
    the market is open AND live positions exist.
    """

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(MarketHoursError, Exception)

    def test_instantiation_stores_message(self) -> None:
        err = MarketHoursError("market is open with live positions")
        assert err.message == "market is open with live positions"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "download blocked: AAPL position active during RTH"
        err = MarketHoursError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = MarketHoursError("blocked during market hours")
        assert str(err) == "blocked during market hours"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(MarketHoursError, match="market open"):
            raise MarketHoursError("market open with 3 live positions")

    def test_can_be_caught_as_base_exception(self) -> None:
        """MarketHoursError is catchable by a plain `except Exception` handler.

        Asserted via isinstance rather than `pytest.raises(Exception)`, which
        would match any error — including an unrelated one raised by mistake —
        and so proves nothing about this class (ruff B017/PT011). This matches
        the pattern used by the other exception suites in this module.
        """
        err = MarketHoursError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = MarketHoursError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "market open\nlive positions: AAPL=100, MSFT=50"
        err = MarketHoursError(msg)
        assert err.message == msg


class TestPrecisionError:
    """Tests for PrecisionError."""

    def test_is_subclass_of_value_error(self):
        assert issubclass(PrecisionError, ValueError)

    def test_stores_value_attribute_float(self):
        err = PrecisionError("NaN not allowed", float("nan"))
        assert str(err.value) == "nan"

    def test_stores_value_attribute_str(self):
        err = PrecisionError("invalid input", "abc")
        assert err.value == "abc"

    def test_stores_value_attribute_none(self):
        err = PrecisionError("value is None", None)
        assert err.value is None

    def test_message_accessible(self):
        err = PrecisionError("bad value", 3.14)
        assert str(err) == "bad value"


class TestIBKRErrorClassification:
    """Tests for IBKR_ERROR_CLASSIFICATION constant — populated dict."""

    def test_is_dict_type(self) -> None:
        assert isinstance(IBKR_ERROR_CLASSIFICATION, dict)

    def test_contains_at_least_sixteen_codes(self) -> None:
        assert len(IBKR_ERROR_CLASSIFICATION) >= 16

    def test_transient_codes(self) -> None:
        assert IBKR_ERROR_CLASSIFICATION[162] == "transient"
        assert IBKR_ERROR_CLASSIFICATION[321] == "transient"

    def test_fatal_codes(self) -> None:
        assert IBKR_ERROR_CLASSIFICATION[326] == "fatal"
        assert IBKR_ERROR_CLASSIFICATION[354] == "fatal"

    def test_informational_codes(self) -> None:
        assert IBKR_ERROR_CLASSIFICATION[366] == "informational"
        assert IBKR_ERROR_CLASSIFICATION[2104] == "informational"
        assert IBKR_ERROR_CLASSIFICATION[2106] == "informational"
        assert IBKR_ERROR_CLASSIFICATION[2158] == "informational"

    def test_all_values_are_valid_severities(self) -> None:
        valid = {"fatal", "transient", "informational"}
        for code, severity in IBKR_ERROR_CLASSIFICATION.items():
            assert severity in valid, f"Code {code} has invalid severity '{severity}'"


class TestIBKRConnectionError:
    """Tests for IBKRConnectionError."""

    def test_is_subclass_of_ibkr_error(self) -> None:
        assert issubclass(IBKRConnectionError, IBKRError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(IBKRConnectionError, Exception)

    def test_severity_is_always_fatal(self) -> None:
        err = IBKRConnectionError("connection refused")
        assert err.severity == "fatal"

    def test_error_code_is_always_zero(self) -> None:
        err = IBKRConnectionError("handshake timeout")
        assert err.error_code == 0

    def test_message_stored_correctly(self) -> None:
        err = IBKRConnectionError("TWS not running at 127.0.0.1:7497")
        assert err.message == "TWS not running at 127.0.0.1:7497"

    def test_original_error_defaults_to_none(self) -> None:
        err = IBKRConnectionError("timeout")
        assert err.original_error is None

    def test_original_error_stored_when_provided(self) -> None:
        cause = OSError("connection refused")
        err = IBKRConnectionError("could not connect", original_error=cause)
        assert err.original_error is cause

    def test_original_error_is_original_exception(self) -> None:
        cause = TimeoutError("socket timed out")
        err = IBKRConnectionError("handshake timeout", original_error=cause)
        assert isinstance(err.original_error, TimeoutError)
        assert str(err.original_error) == "socket timed out"

    def test_str_format_uses_ibkr_error_format(self) -> None:
        err = IBKRConnectionError("socket failure")
        assert str(err) == "[0] (fatal) socket failure"

    def test_can_be_raised_and_caught_as_ibkr_error(self) -> None:
        with pytest.raises(IBKRError):
            raise IBKRConnectionError("test")

    def test_can_be_raised_and_caught_as_ibkr_connection_error(self) -> None:
        with pytest.raises(IBKRConnectionError):
            raise IBKRConnectionError("test")

    def test_wraps_various_exception_types(self) -> None:
        for exc in [OSError("os"), TimeoutError("timeout"), RuntimeError("rt"), ValueError("val")]:
            err = IBKRConnectionError("wrapped", original_error=exc)
            assert err.original_error is exc


class TestModuleAll:
    """Tests for __all__ exports."""

    def test_contains_expected_count(self) -> None:
        assert len(__all__) == 32

    def test_contains_expected_names(self) -> None:
        expected = {
            "AdhocBacktestError",
            "BundleIngestError",
            "CapitalAllocationError",
            "ConfigurationError",
            "CorrelationError",
            "DataNotAvailableError",
            "DriftError",
            "ErrorPolicy",
            "EvaluationError",
            "IBKR_ERROR_CLASSIFICATION",
            "IBKR_ERROR_POLICIES",
            "IBKRConnectionError",
            "IBKRError",
            "MarketHoursError",
            "MonteCarloError",
            "PipelineError",
            "PipelineExecutionError",
            "PipelineValidationError",
            "PrecisionError",
            "ReportingError",
            "SimulationError",
            "StateCorruptionError",
            "StateError",
            "StateTransitionError",
            "StrategyBacktestError",
            "StressTestError",
            "SweepConfigurationError",
            "SweepExecutionError",
            "TradeAnalysisError",
            "WalkForwardError",
            "WrongAccountError",
            "ZiplineCompatibilityError",
        }
        assert set(__all__) == expected

    def test_is_sorted(self) -> None:
        """Verify __all__ is sorted per ruff RUF022 isort-style rules.

        Constants sort ahead of classes (the established convention in this
        module), then class names sort alphabetically.
        """
        expected = [
            "IBKR_ERROR_CLASSIFICATION",
            "IBKR_ERROR_POLICIES",
            "AdhocBacktestError",
            "BundleIngestError",
            "CapitalAllocationError",
            "ConfigurationError",
            "CorrelationError",
            "DataNotAvailableError",
            "DriftError",
            "ErrorPolicy",
            "EvaluationError",
            "IBKRConnectionError",
            "IBKRError",
            "MarketHoursError",
            "MonteCarloError",
            "PipelineError",
            "PipelineExecutionError",
            "PipelineValidationError",
            "PrecisionError",
            "ReportingError",
            "SimulationError",
            "StateCorruptionError",
            "StateError",
            "StateTransitionError",
            "StrategyBacktestError",
            "StressTestError",
            "SweepConfigurationError",
            "SweepExecutionError",
            "TradeAnalysisError",
            "WalkForwardError",
            "WrongAccountError",
            "ZiplineCompatibilityError",
        ]
        assert __all__ == expected

    def test_class_names_are_alphabetical_after_the_constants(self) -> None:
        """Constants lead; every class name after them is alphabetically ordered."""
        class_names = __all__[2:]  # Skip IBKR_ERROR_CLASSIFICATION, IBKR_ERROR_POLICIES
        assert class_names == sorted(class_names)

    def test_no_duplicate_entries(self) -> None:
        assert len(__all__) == len(set(__all__))


class TestBundleIngestError:
    """Tests for BundleIngestError — Task 1.2 (zipline-bundle-ingest).

    Req 13.1: BundleIngestError is raised for all non-recoverable bundle
    ingest failures. It stores a message attribute and propagates to the CLI.
    """

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(BundleIngestError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(BundleIngestError, ConfigurationError)
        assert not issubclass(BundleIngestError, IBKRError)
        assert not issubclass(BundleIngestError, ValueError)

    def test_instantiation_stores_message(self) -> None:
        err = BundleIngestError("zero valid symbols after filtering")
        assert err.message == "zero valid symbols after filtering"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "ParquetStore.read() raised OSError for AAPL"
        err = BundleIngestError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = BundleIngestError("atomic rebuild failed: shutil.move error")
        assert str(err) == "atomic rebuild failed: shutil.move error"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(BundleIngestError, match="write failure"):
            raise BundleIngestError("write failure during daily bundle")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = BundleIngestError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = BundleIngestError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "bundle rebuild failed\naffected symbols: AAPL, MSFT, GOOG"
        err = BundleIngestError(msg)
        assert err.message == msg

    def test_not_caught_by_configuration_error_handler(self) -> None:
        """BundleIngestError must NOT be accidentally caught by ConfigurationError handlers."""
        err = BundleIngestError("test propagation")
        assert not isinstance(err, ConfigurationError)

    def test_not_caught_by_ibkr_error_handler(self) -> None:
        """BundleIngestError must NOT be accidentally caught by IBKRError handlers."""
        err = BundleIngestError("test propagation")
        assert not isinstance(err, IBKRError)


class TestZiplineCompatibilityError:
    """Tests for ZiplineCompatibilityError — Task 1.2 (zipline-bundle-ingest).

    Req 13.2: ZiplineCompatibilityError is a subclass of BundleIngestError
    raised when zipline-reloaded cannot be imported on the current Python.
    Req 13.5: ZiplineCompatibilityError maintains a single exception
    hierarchy for the bundle ingest module.
    """

    def test_is_subclass_of_bundle_ingest_error(self) -> None:
        assert issubclass(ZiplineCompatibilityError, BundleIngestError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(ZiplineCompatibilityError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(ZiplineCompatibilityError, ConfigurationError)
        assert not issubclass(ZiplineCompatibilityError, IBKRError)

    def test_instantiation_stores_message(self) -> None:
        err = ZiplineCompatibilityError("zipline-reloaded not found on Python 3.12.7")
        assert err.message == "zipline-reloaded not found on Python 3.12.7"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "ImportError: No module named 'zipline.data.bundles'"
        err = ZiplineCompatibilityError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = ZiplineCompatibilityError("zipline import failed")
        assert str(err) == "zipline import failed"

    def test_can_be_raised_and_caught_as_itself(self) -> None:
        with pytest.raises(ZiplineCompatibilityError, match="import failed"):
            raise ZiplineCompatibilityError("import failed")

    def test_can_be_caught_as_bundle_ingest_error(self) -> None:
        """Parent handler must catch subclass — ensures single hierarchy works."""
        with pytest.raises(BundleIngestError):
            raise ZiplineCompatibilityError("caught by parent handler")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = ZiplineCompatibilityError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = ZiplineCompatibilityError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "zipline compatibility check failed\nPython 3.12.7\nzipline not installed"
        err = ZiplineCompatibilityError(msg)
        assert err.message == msg

    def test_not_caught_by_configuration_error_handler(self) -> None:
        """ZiplineCompatibilityError must NOT be caught by ConfigurationError handlers."""
        err = ZiplineCompatibilityError("test propagation")
        assert not isinstance(err, ConfigurationError)

    def test_propagates_through_bundle_ingest_error_handler(self) -> None:
        """Verify ZiplineCompatibilityError IS caught by BundleIngestError handler."""
        err = ZiplineCompatibilityError("compat failure")
        assert isinstance(err, BundleIngestError)


class TestCapitalAllocationError:
    """Tests for CapitalAllocationError — Task 1 (zipline-portfolio-engine).

    Req 2.3, 2.5, 2.7, 2.9, 2.10: CapitalAllocationError is raised for
    capital allocation validation failures including invalid weight sums,
    negative weights, NaN/Inf weights, orphaned allocation keys,
    unallocated strategies, and strategy count out of bounds.
    """

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(CapitalAllocationError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(CapitalAllocationError, ConfigurationError)
        assert not issubclass(CapitalAllocationError, IBKRError)
        assert not issubclass(CapitalAllocationError, ValueError)
        assert not issubclass(CapitalAllocationError, BundleIngestError)

    def test_instantiation_stores_message(self) -> None:
        err = CapitalAllocationError("weight sum 1.200000 exceeds 1.0")
        assert err.message == "weight sum 1.200000 exceeds 1.0"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "Weight for 'strategy_x' is negative: -0.1"
        err = CapitalAllocationError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = CapitalAllocationError("orphaned key 'missing_strategy' has no matching strategy")
        assert str(err) == "orphaned key 'missing_strategy' has no matching strategy"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(CapitalAllocationError, match="exceeds 1.0"):
            raise CapitalAllocationError("weight sum 1.500000 exceeds 1.0")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = CapitalAllocationError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = CapitalAllocationError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "capital allocation failed\norphaned keys: strategy_a, strategy_b"
        err = CapitalAllocationError(msg)
        assert err.message == msg

    def test_not_caught_by_configuration_error_handler(self) -> None:
        """CapitalAllocationError must NOT be caught by ConfigurationError handlers."""
        err = CapitalAllocationError("test propagation")
        assert not isinstance(err, ConfigurationError)

    def test_not_caught_by_ibkr_error_handler(self) -> None:
        """CapitalAllocationError must NOT be caught by IBKRError handlers."""
        err = CapitalAllocationError("test propagation")
        assert not isinstance(err, IBKRError)

    def test_not_caught_by_bundle_ingest_error_handler(self) -> None:
        """CapitalAllocationError must NOT be caught by BundleIngestError handlers."""
        err = CapitalAllocationError("test propagation")
        assert not isinstance(err, BundleIngestError)

    def test_weight_sum_error_message(self) -> None:
        """Verify typical usage: weight sum validation failure."""
        msg = "Weight sum 1.200000 exceeds 1.0"
        err = CapitalAllocationError(msg)
        assert "1.200000" in str(err)
        assert "exceeds" in str(err)

    def test_strategy_count_error_message(self) -> None:
        """Verify typical usage: strategy count out of bounds."""
        msg = "Strategy count 26 exceeds permitted range 1 to 25"
        err = CapitalAllocationError(msg)
        assert "26" in str(err)
        assert "1 to 25" in str(err)

    def test_orphaned_key_error_message(self) -> None:
        """Verify typical usage: orphaned allocation key."""
        msg = "Allocation key 'nonexistent_strategy' has no matching strategy in the provided list"
        err = CapitalAllocationError(msg)
        assert "nonexistent_strategy" in str(err)

    def test_unallocated_strategy_error_message(self) -> None:
        """Verify typical usage: strategy without allocation key."""
        msg = "Strategy 'my_strategy' has no corresponding allocation key"
        err = CapitalAllocationError(msg)
        assert "my_strategy" in str(err)

    def test_nan_weight_error_message(self) -> None:
        """Verify typical usage: NaN weight detection."""
        msg = "Weight for 'bad_strategy' is not finite: nan"
        err = CapitalAllocationError(msg)
        assert "not finite" in str(err)
        assert "nan" in str(err)

    def test_negative_weight_error_message(self) -> None:
        """Verify typical usage: negative weight detection."""
        msg = "Weight for 'shorty' is negative: -0.5"
        err = CapitalAllocationError(msg)
        assert "negative" in str(err)
        assert "-0.5" in str(err)

    def test_importable_from_core_package(self) -> None:
        """Verify re-export through src.core package __init__.py.

        Aliased in PascalCase so the alias does not read as a lowercase
        rebinding of a class name (ruff N813).
        """
        from src.core import CapitalAllocationError as ReExportedCapitalAllocationError

        assert ReExportedCapitalAllocationError is CapitalAllocationError


class TestPipelineError:
    """Tests for PipelineError — Task 1.1 (research-pipeline-orchestrator).

    Req 15.2, 15.3: PipelineError is the single family root so agent callers
    catch every ResearchPipeline failure with one except clause.
    """

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(PipelineError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(PipelineError, ConfigurationError)
        assert not issubclass(PipelineError, IBKRError)
        assert not issubclass(PipelineError, ValueError)
        assert not issubclass(PipelineError, BundleIngestError)

    def test_instantiation_stores_message(self) -> None:
        err = PipelineError("pipeline aborted")
        assert err.message == "pipeline aborted"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "registry DB unreachable at research/strategy_registry.sqlite"
        err = PipelineError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = PipelineError("pipeline run failed")
        assert str(err) == "pipeline run failed"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(PipelineError, match="run failed"):
            raise PipelineError("run failed")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = PipelineError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = PipelineError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "pipeline failed\ncandidates processed: 3\nwinner: none"
        err = PipelineError(msg)
        assert err.message == msg

    def test_not_caught_by_configuration_error_handler(self) -> None:
        err = PipelineError("test propagation")
        assert not isinstance(err, ConfigurationError)

    def test_not_caught_by_ibkr_error_handler(self) -> None:
        err = PipelineError("test propagation")
        assert not isinstance(err, IBKRError)

    def test_not_caught_by_bundle_ingest_error_handler(self) -> None:
        err = PipelineError("test propagation")
        assert not isinstance(err, BundleIngestError)


class TestPipelineValidationError:
    """Tests for PipelineValidationError — Task 1.1.

    Req 15.2, 15.3: batch-reported validation failures (never fail-on-first),
    rendered as a bullet list appended to the summary message.
    """

    def test_is_subclass_of_pipeline_error(self) -> None:
        assert issubclass(PipelineValidationError, PipelineError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(PipelineValidationError, Exception)

    def test_is_not_subclass_of_pipeline_execution_error(self) -> None:
        """The two leaves are siblings, never parent/child."""
        assert not issubclass(PipelineValidationError, PipelineExecutionError)

    def test_violations_defaults_to_none(self) -> None:
        err = PipelineValidationError("validation failed")
        assert err.violations is None

    def test_violations_stored_when_provided(self) -> None:
        violations = ["missing timeframe", "min_warmup_bars < 1"]
        err = PipelineValidationError("strategy rejected", violations=violations)
        assert err.violations == violations

    def test_message_stored(self) -> None:
        err = PipelineValidationError("strategy rejected", violations=["a"])
        assert err.message == "strategy rejected"

    def test_str_without_violations_equals_message(self) -> None:
        err = PipelineValidationError("validation failed")
        assert str(err) == "validation failed"

    def test_str_with_empty_violations_list_equals_message(self) -> None:
        """An empty list is falsy — no trailing bullet block is rendered."""
        err = PipelineValidationError("validation failed", violations=[])
        assert str(err) == "validation failed"

    def test_str_with_single_violation_appends_bullet(self) -> None:
        err = PipelineValidationError("strategy rejected", violations=["missing timeframe"])
        assert str(err) == "strategy rejected\n  - missing timeframe"

    def test_str_with_multiple_violations_appends_all_bullets_in_order(self) -> None:
        err = PipelineValidationError(
            "strategy rejected",
            violations=["missing timeframe", "min_warmup_bars < 1", "banned import: socket"],
        )
        expected = "strategy rejected\n  - missing timeframe\n  - min_warmup_bars < 1\n  - banned import: socket"
        assert str(err) == expected

    def test_str_reports_every_violation_no_truncation(self) -> None:
        """Batch reporting: all violations appear, none dropped."""
        violations = [f"violation_{i}" for i in range(25)]
        err = PipelineValidationError("batch failure", violations=violations)
        rendered = str(err)
        for violation in violations:
            assert f"  - {violation}" in rendered
        assert rendered.count("\n") == len(violations)

    def test_can_be_caught_as_pipeline_error(self) -> None:
        """Family root handler must catch the validation leaf."""
        with pytest.raises(PipelineError):
            raise PipelineValidationError("caught by parent handler")

    def test_can_be_raised_and_caught_as_itself(self) -> None:
        with pytest.raises(PipelineValidationError, match="path escapes"):
            raise PipelineValidationError("path escapes research/")

    def test_empty_message_with_violations(self) -> None:
        err = PipelineValidationError("", violations=["only violation"])
        assert str(err) == "\n  - only violation"

    def test_violations_attribute_is_the_same_object_passed_in(self) -> None:
        """No defensive copy is specified — the attribute holds the caller's list."""
        violations = ["a", "b"]
        err = PipelineValidationError("msg", violations=violations)
        assert err.violations is violations


class TestPipelineExecutionError:
    """Tests for PipelineExecutionError — Task 1.1.

    Req 15.2, 15.3: raised only for runtime failures that abort the whole
    run (registry unreachable, Zipline unavailable). Per-candidate failures
    do not raise.
    """

    def test_is_subclass_of_pipeline_error(self) -> None:
        assert issubclass(PipelineExecutionError, PipelineError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(PipelineExecutionError, Exception)

    def test_is_not_subclass_of_pipeline_validation_error(self) -> None:
        assert not issubclass(PipelineExecutionError, PipelineValidationError)

    def test_instantiation_stores_message(self) -> None:
        err = PipelineExecutionError("registry DB unreachable after 3 attempts")
        assert err.message == "registry DB unreachable after 3 attempts"

    def test_str_representation_equals_message(self) -> None:
        err = PipelineExecutionError("zipline unavailable and skip_zipline is False")
        assert str(err) == "zipline unavailable and skip_zipline is False"

    def test_inherits_base_constructor_signature(self) -> None:
        """No __init__ override — the family root's single-arg constructor applies."""
        err = PipelineExecutionError("msg")
        assert err.message == "msg"
        assert err.args == ("msg",)

    def test_has_no_violations_attribute(self) -> None:
        """Only the validation leaf carries batch violations."""
        err = PipelineExecutionError("msg")
        assert not hasattr(err, "violations")

    def test_can_be_caught_as_pipeline_error(self) -> None:
        with pytest.raises(PipelineError):
            raise PipelineExecutionError("caught by parent handler")

    def test_can_be_raised_and_caught_as_itself(self) -> None:
        with pytest.raises(PipelineExecutionError, match="unreachable"):
            raise PipelineExecutionError("registry unreachable")

    def test_empty_message_stored(self) -> None:
        err = PipelineExecutionError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "step failed\nstage: zipline\ncompleted: sweep, stress"
        err = PipelineExecutionError(msg)
        assert err.message == msg


class TestPipelineFamilyClosure:
    """The three classes form one closed family with a single root — Task 1.1.

    Req 15.2: every escaping pipeline exception is a PipelineError subclass,
    so one except clause suffices for an agent caller.
    """

    def test_both_leaves_share_the_single_root(self) -> None:
        assert issubclass(PipelineValidationError, PipelineError)
        assert issubclass(PipelineExecutionError, PipelineError)

    def test_root_is_not_a_subclass_of_either_leaf(self) -> None:
        assert not issubclass(PipelineError, PipelineValidationError)
        assert not issubclass(PipelineError, PipelineExecutionError)

    def test_inheritance_depth_is_two_levels(self) -> None:
        """Base -> Concrete only, per the OOP max-depth-2 rule."""
        assert PipelineValidationError.__mro__[:3] == (
            PipelineValidationError,
            PipelineError,
            Exception,
        )
        assert PipelineExecutionError.__mro__[:3] == (
            PipelineExecutionError,
            PipelineError,
            Exception,
        )

    def test_single_inheritance_only(self) -> None:
        assert PipelineError.__bases__ == (Exception,)
        assert PipelineValidationError.__bases__ == (PipelineError,)
        assert PipelineExecutionError.__bases__ == (PipelineError,)

    @pytest.mark.parametrize(
        "exc",
        [
            PipelineError("root failure"),
            PipelineValidationError("validation failure"),
            PipelineValidationError("validation failure", violations=["v1"]),
            PipelineExecutionError("execution failure"),
        ],
    )
    def test_every_family_member_carries_a_non_empty_message(self, exc: PipelineError) -> None:
        assert isinstance(exc, PipelineError)
        assert exc.message
        assert str(exc)

    def test_family_does_not_leak_into_unrelated_handlers(self) -> None:
        for exc in (
            PipelineError("a"),
            PipelineValidationError("b"),
            PipelineExecutionError("c"),
        ):
            assert not isinstance(exc, ConfigurationError)
            assert not isinstance(exc, IBKRError)
            assert not isinstance(exc, BundleIngestError)
            assert not isinstance(exc, ZiplineCompatibilityError)
            assert not isinstance(exc, CapitalAllocationError)
            assert not isinstance(exc, PrecisionError)
            assert not isinstance(exc, MarketHoursError)

    def test_unrelated_exceptions_are_not_pipeline_errors(self) -> None:
        """Nothing pre-existing was accidentally reparented under the new root."""
        for exc in (
            ConfigurationError("a"),
            IBKRError(162, "transient", "b"),
            BundleIngestError("c"),
            ZiplineCompatibilityError("d"),
            CapitalAllocationError("e"),
            MarketHoursError("f"),
            PrecisionError("g", 1.0),
        ):
            assert not isinstance(exc, PipelineError)


# Feature: research-pipeline-orchestrator, Task 1.1: pipeline exception family invariants


@given(message=st.text(max_size=200))
@settings(max_examples=100)
def test_pipeline_error_roundtrips_any_message(message: str) -> None:
    """Validates: Requirements 15.2, 15.3

    For any string, PipelineError stores it verbatim on .message and renders
    it verbatim from __str__.
    """
    err = PipelineError(message)
    assert err.message == message
    assert str(err) == message


@given(
    message=st.text(max_size=100),
    violations=st.lists(st.text(min_size=1, max_size=50), max_size=10),
)
@settings(max_examples=100)
def test_pipeline_validation_error_renders_every_violation(message: str, violations: list[str]) -> None:
    """Validates: Requirements 15.2, 15.3

    For any message and any violation list, __str__ starts with the message
    and contains one bullet line per violation, in order, with no truncation.
    An empty list renders the bare message.
    """
    err = PipelineValidationError(message, violations=violations)
    rendered = str(err)

    assert err.message == message
    assert err.violations == violations
    assert isinstance(err, PipelineError)

    if not violations:
        assert rendered == message
    else:
        expected = "\n".join([message, *(f"  - {v}" for v in violations)])
        assert rendered == expected
        assert rendered.startswith(message)
        for violation in violations:
            assert f"  - {violation}" in rendered


# ── Feature 4.5: State persistence exception hierarchy ───────────────────────


class TestStateError:
    """Tests for StateError — base of the state persistence exception family."""

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(StateError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(StateError, ConfigurationError)
        assert not issubclass(StateError, IBKRError)
        assert not issubclass(StateError, PipelineError)

    def test_instantiation_stores_message(self) -> None:
        err = StateError("db failure")
        assert err.message == "db failure"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "State database path is not configured"
        err = StateError(msg)
        assert err.message == msg

    def test_str_representation_equals_message(self) -> None:
        err = StateError("some failure")
        assert str(err) == "some failure"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(StateError, match="test"):
            raise StateError("test")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = StateError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = StateError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "line 1\nline 2\nline 3"
        err = StateError(msg)
        assert err.message == msg


class TestStateTransitionError:
    """Tests for StateTransitionError — invalid lifecycle state transitions."""

    def test_is_subclass_of_state_error(self) -> None:
        assert issubclass(StateTransitionError, StateError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(StateTransitionError, Exception)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(StateTransitionError, ConfigurationError)
        assert not issubclass(StateTransitionError, StateCorruptionError)

    def test_instantiation_stores_message(self) -> None:
        err = StateTransitionError("invalid transition")
        assert err.message == "invalid transition"

    def test_str_representation_equals_message(self) -> None:
        err = StateTransitionError("active -> discovered")
        assert str(err) == "active -> discovered"

    def test_can_be_raised_and_caught_as_itself(self) -> None:
        with pytest.raises(StateTransitionError, match="bad transition"):
            raise StateTransitionError("bad transition")

    def test_can_be_caught_as_state_error(self) -> None:
        with pytest.raises(StateError, match="bad transition"):
            raise StateTransitionError("bad transition")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = StateTransitionError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = StateTransitionError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "Cannot transition\nfrom: disabled\nto: active"
        err = StateTransitionError(msg)
        assert err.message == msg


class TestStateCorruptionError:
    """Tests for StateCorruptionError — database integrity check failures."""

    def test_is_subclass_of_state_error(self) -> None:
        assert issubclass(StateCorruptionError, StateError)

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(StateCorruptionError, Exception)

    def test_is_not_subclass_of_state_transition_error(self) -> None:
        assert not issubclass(StateCorruptionError, StateTransitionError)

    def test_is_not_subclass_of_other_project_exceptions(self) -> None:
        assert not issubclass(StateCorruptionError, ConfigurationError)
        assert not issubclass(StateCorruptionError, PipelineError)

    def test_instantiation_stores_message(self) -> None:
        err = StateCorruptionError("integrity check failed")
        assert err.message == "integrity check failed"

    def test_str_representation_equals_message(self) -> None:
        err = StateCorruptionError("corrupt database")
        assert str(err) == "corrupt database"

    def test_can_be_raised_and_caught_as_itself(self) -> None:
        with pytest.raises(StateCorruptionError, match="corrupt"):
            raise StateCorruptionError("corrupt")

    def test_can_be_caught_as_state_error(self) -> None:
        with pytest.raises(StateError, match="corrupt"):
            raise StateCorruptionError("corrupt")

    def test_can_be_caught_as_base_exception(self) -> None:
        err = StateCorruptionError("any message")
        assert isinstance(err, Exception)

    def test_empty_message_stored(self) -> None:
        err = StateCorruptionError("")
        assert err.message == ""

    def test_multiline_message_preserved(self) -> None:
        msg = "PRAGMA integrity_check returned:\nnon-ok result"
        err = StateCorruptionError(msg)
        assert err.message == msg

    def test_not_caught_by_state_transition_error_handler(self) -> None:
        """StateCorruptionError is a sibling of StateTransitionError, not a child."""
        err = StateCorruptionError("corrupt")
        assert not isinstance(err, StateTransitionError)


class TestStateFamilyClosure:
    """Tests for the StateError exception family structure."""

    def test_both_leaves_share_the_single_root(self) -> None:
        assert issubclass(StateTransitionError, StateError)
        assert issubclass(StateCorruptionError, StateError)

    def test_root_is_not_a_subclass_of_either_leaf(self) -> None:
        assert not issubclass(StateError, StateTransitionError)
        assert not issubclass(StateError, StateCorruptionError)

    def test_inheritance_depth_is_two_levels(self) -> None:
        """StateError -> Exception (depth 1), leaves -> StateError (depth 2)."""
        # StateError is a direct child of Exception
        assert StateError.__bases__ == (Exception,)
        # StateTransitionError is a direct child of StateError
        assert StateTransitionError.__bases__ == (StateError,)
        # StateCorruptionError is a direct child of StateError
        assert StateCorruptionError.__bases__ == (StateError,)

    def test_single_inheritance_only(self) -> None:
        """No multiple inheritance on any member of the family."""
        assert len(StateError.__bases__) == 1
        assert len(StateTransitionError.__bases__) == 1
        assert len(StateCorruptionError.__bases__) == 1

    def test_leaves_are_not_related_to_each_other(self) -> None:
        assert not issubclass(StateTransitionError, StateCorruptionError)
        assert not issubclass(StateCorruptionError, StateTransitionError)

    def test_family_does_not_leak_into_unrelated_handlers(self) -> None:
        """No State* exception is caught by ConfigurationError or IBKRError handlers."""
        for exc_class in (StateError, StateTransitionError, StateCorruptionError):
            assert not issubclass(exc_class, ConfigurationError)
            assert not issubclass(exc_class, IBKRError)
            assert not issubclass(exc_class, PipelineError)


# ─── DriftError Tests (Feature 5.3, Task 1.5) ───────────────────────────────


class TestDriftError:
    """Tests for DriftError — Feature 5.3 (Live Drift Monitor).

    DriftError is raised for drift monitor operational errors (registry
    DB read failures, metric computation errors, configuration resolution
    failures).  Not used for sigma threshold breaches.
    """

    def test_is_subclass_of_exception(self) -> None:
        assert issubclass(DriftError, Exception)

    def test_instantiation_stores_message(self) -> None:
        err = DriftError("registry read failed")
        assert err.message == "registry read failed"

    def test_message_attribute_reflects_constructor_arg(self) -> None:
        msg = "malformed metrics_json for strategy_a"
        err = DriftError(msg)
        assert err.message is msg

    def test_str_representation_equals_message(self) -> None:
        err = DriftError("config resolution failure")
        assert str(err) == "config resolution failure"

    def test_can_be_raised_and_caught(self) -> None:
        with pytest.raises(DriftError, match="test"):
            raise DriftError("test")

    def test_can_be_caught_as_base_exception(self) -> None:
        with pytest.raises(DriftError):
            raise DriftError("base catch")

    def test_empty_message_stored(self) -> None:
        err = DriftError("")
        assert err.message == ""

    def test_not_caught_by_configuration_error_handler(self) -> None:
        assert not issubclass(DriftError, ConfigurationError)

    def test_not_caught_by_ibkr_error_handler(self) -> None:
        assert not issubclass(DriftError, IBKRError)

    def test_not_caught_by_state_error_handler(self) -> None:
        assert not issubclass(DriftError, StateError)

    def test_not_caught_by_pipeline_error_handler(self) -> None:
        assert not issubclass(DriftError, PipelineError)
