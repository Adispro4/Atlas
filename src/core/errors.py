"""Custom exception hierarchy for the core module.

Provides structured error types for configuration failures,
IBKR API errors (with severity classification), precision
boundary violations, and market hours safety gate rejections.
"""

from dataclasses import dataclass
from typing import Literal as TypingLiteral


__all__: list[str] = [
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

_VALID_SEVERITIES: frozenset[str] = frozenset({"fatal", "transient", "informational"})


class ConfigurationError(Exception):
    """Raised for all configuration-related failures."""


class CorrelationError(Exception):
    """Raised for correlation-specific validation failures.

    Covers: empty equity curve, invalid compare_statuses, strategies table
    inaccessible, and general correlation orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class IBKRError(Exception):
    """Raised for IBKR API errors with severity classification."""

    def __init__(self, error_code: int, severity: str, message: str) -> None:
        if severity not in _VALID_SEVERITIES:
            raise ValueError(f"Invalid severity '{severity}'. Allowed values: {sorted(_VALID_SEVERITIES)}")
        self.error_code: int = error_code
        self.severity: str = severity
        self.message: str = message
        super().__init__(str(self))

    def __str__(self) -> str:
        return f"[{self.error_code}] ({self.severity}) {self.message}"


class IBKRConnectionError(IBKRError):
    """Raised on fatal connection failures (handshake, socket, timeout).

    Wraps the original exception for diagnostic context while presenting
    a uniform IBKRError interface to callers.
    """

    def __init__(self, message: str, original_error: Exception | None = None) -> None:
        self.original_error: Exception | None = original_error
        super().__init__(error_code=0, severity="fatal", message=message)


class WrongAccountError(IBKRConnectionError):
    """TWS is logged in to an account that does not fit the trading mode."""


class MarketHoursError(Exception):
    """Raised when a historical download is blocked by the market hours safety gate.

    The gate rejects downloads when BOTH conditions are true simultaneously:

    - The market is currently open (09:30-16:00 US/Eastern, Monday-Friday)
    - Live positions exist in ``live_state.sqlite``

    A download is permitted when EITHER condition is false:

    - The market is closed (any time outside 09:30-16:00 ET, or weekend), OR
    - The market is open but no live positions are held
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class PrecisionError(ValueError):
    """Raised when to_execution_decimal() encounters an unconvertible value."""

    def __init__(self, message: str, value: object) -> None:
        self.value: object = value
        super().__init__(message)


class ReportingError(Exception):
    """Raised for report-specific input validation failures.

    Covers: missing SweepOutput metadata fields, unsafe characters in
    strategy_name or symbol path components, and invalid report inputs
    that must be rejected before any file I/O occurs.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class SweepConfigurationError(ConfigurationError):
    """Raised for parameter sweep configuration validation failures.

    Covers invalid grid definitions, weight constraint violations,
    and sweep config YAML parsing/validation errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class SimulationError(Exception):
    """Raised for portfolio simulation failures (Feature 9.7).

    Covers: invalid OHLCV data (missing columns, zero/negative prices,
    non-monotonic index, duplicate timestamps, non-UTC timezone),
    all-symbols-excluded, and general simulation orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class SweepExecutionError(Exception):
    """Raised for non-recoverable sweep runtime failures.

    Covers simulation failures, memory budget exceeded errors,
    and data availability issues that prevent sweep completion.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class StateError(Exception):
    """Base for all state persistence failures (Feature 4.5).

    Raised when ``StatePersistence`` encounters a non-recoverable error
    during database operations, connection management, or rehydration.
    Every state-specific exception is a subclass, so callers can catch
    the whole family with a single ``except`` clause.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class StateTransitionError(StateError):
    """Raised when a strategy lifecycle state transition is invalid.

    Covers: transition pairs not in the allowed transitions table,
    attempts to transition out of the terminal ``disabled`` state,
    and strategy names not registered in the ``strategy_state`` table.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class StateCorruptionError(StateError):
    """Raised when ``live_state.sqlite`` fails ``PRAGMA integrity_check``.

    Signals that the database file is corrupted and no valid backup
    could be restored.  The process MUST halt — continued operation
    with a corrupt state database risks incorrect position tracking
    and order submission.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class StressTestError(Exception):
    """Raised for cross-dataset stress testing failures.

    Covers: strategy not found in Registry DB, ineligible strategy status,
    invalid strategy name pattern, NULL/invalid optimized_parameters,
    empty or oversized scenario lists, simulation exceptions, and
    general stress test orchestration failures.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class DataNotAvailableError(Exception):
    """Raised when requested Parquet data is unavailable for stress testing.

    Reports ALL missing symbols in a single error (batch reporting, not
    fail-on-first). Each entry in ``missing_symbols`` provides the symbol,
    bar_size, requested date range, available date range (if partial data
    exists), and the exact ``research.py download`` command to fetch the
    missing data.

    Attributes
    ----------
    message : str
        Human-readable summary of the data availability failure.
    missing_symbols : list[dict[str, str]]
        Structured diagnostic entries. Each dict contains:
        - ``symbol``: The trading symbol (e.g., "AAPL")
        - ``bar_size``: The requested bar size (e.g., "5 mins")
        - ``requested_start``: Start of the requested range (ISO 8601)
        - ``requested_end``: End of the requested range (ISO 8601)
        - ``available_start``: Start of available data (nullable str)
        - ``available_end``: End of available data (nullable str)
        - ``download_command``: Exact CLI command to fetch missing data
    """

    def __init__(self, message: str, missing_symbols: list[dict[str, str]]) -> None:
        self.message: str = message
        self.missing_symbols: list[dict[str, str]] = missing_symbols
        super().__init__(message)

    def __str__(self) -> str:
        parts = [self.message]
        for entry in self.missing_symbols:
            parts.append(
                f"  - {entry['symbol']} ({entry['bar_size']}): "
                f"requested {entry['requested_start']} to {entry['requested_end']}"
            )
            if entry.get("available_start"):
                parts.append(f"    available: {entry['available_start']} to {entry['available_end']}")
            parts.append(f"    fix: {entry['download_command']}")
        return "\n".join(parts)


class DriftError(Exception):
    """Raised for drift monitor operational errors.

    Not used for sigma threshold breaches (those are escalation actions, not
    errors).  Used for: registry DB read failures, metric computation
    errors, configuration resolution failures.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class AdhocBacktestError(Exception):
    """Raised for all ad-hoc backtest validation, config, and execution failures.

    Covers: YAML parsing errors, unsafe YAML tags, Pydantic validation failures,
    data availability issues, unknown indicator functions, dangling signal rule
    references, promotion validation gate failures, and general ad-hoc backtest
    orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class BundleIngestError(Exception):
    """Raised for all non-recoverable bundle ingest failures.

    Covers: Zipline write failures, zero-symbol bundles, ParquetStore
    read errors during ingest, and atomic rebuild failures.

    Must propagate to the calling CLI for exit code reporting — never
    caught internally by the bundle ingest module.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class CapitalAllocationError(Exception):
    """Raised for capital allocation validation failures.

    Covers: invalid weight sums, negative weights, NaN/Inf weights,
    orphaned allocation keys, unallocated strategies, strategy count
    out of bounds (0 or >25).
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class EvaluationError(Exception):
    """Raised for evaluation pipeline failures.

    Covers: unreachable registry DB, metric reconstruction failures,
    invalid pipeline configuration, and insufficient metrics for evaluation.

    Structured diagnostic fields provide context when metrics are insufficient:
    - available_metrics: dict of present metric keys and their values
    - missing_metrics: list of required but absent metric keys
    - strategy_name: the strategy that failed evaluation
    - metrics_timestamp: timestamp of the registry row examined

    All optional fields default to None for simple error cases (e.g., DB
    unreachable) where structured diagnostics are not applicable.
    """

    def __init__(
        self,
        message: str,
        available_metrics: dict[str, float | None] | None = None,
        missing_metrics: list[str] | None = None,
        strategy_name: str | None = None,
        metrics_timestamp: str | None = None,
    ) -> None:
        self.message: str = message
        self.available_metrics: dict[str, float | None] | None = available_metrics
        self.missing_metrics: list[str] | None = missing_metrics
        self.strategy_name: str | None = strategy_name
        self.metrics_timestamp: str | None = metrics_timestamp
        super().__init__(message)

    def __str__(self) -> str:
        parts = [self.message]
        if self.strategy_name is not None:
            parts.append(f"strategy={self.strategy_name}")
        if self.missing_metrics:
            parts.append(f"missing={self.missing_metrics}")
        return " | ".join(parts)


class ZiplineCompatibilityError(BundleIngestError):
    """Raised when zipline-reloaded cannot be imported on the current Python.

    Subclass of BundleIngestError so callers catching the parent also
    catch compatibility failures.  Produced by the deferred import
    check in ZiplineBundleIngest._check_zipline_imports().
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)


class PipelineError(Exception):
    """Base for all research pipeline failures (Feature 3.8).

    Every exception raised by ``ResearchPipeline`` is a subclass, so agent
    callers can catch the whole family with a single ``except`` clause.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class PipelineValidationError(PipelineError):
    """Raised for input, configuration, and schema validation failures.

    Covers: strategy validation-gate rejection, unregistered strategy on
    the resume path, SweepOutput deserialization failure, ``--from-sweep``
    path escaping the ``research/`` directory, range-based ParameterSpace
    passed to ``run_adhoc()``, unknown source value, and missing data
    detected at dry-run time.

    Attributes
    ----------
    message : str
        Human-readable summary.
    violations : list[str] | None
        Individual validation failures, batch-reported (never fail-on-first).
    """

    def __init__(self, message: str, violations: list[str] | None = None) -> None:
        self.violations: list[str] | None = violations
        super().__init__(message)

    def __str__(self) -> str:
        if not self.violations:
            return self.message
        return "\n".join([self.message, *(f"  - {v}" for v in self.violations)])


class PipelineExecutionError(PipelineError):
    """Raised for runtime step failures that abort the whole pipeline run.

    Reserved for failures no candidate can survive: registry DB unreachable
    after retry exhaustion, Zipline unavailable when ``skip_zipline`` is
    False, bundle ingest failure. Per-candidate failures do NOT raise —
    they set the candidate's status to ``"error"`` and the loop continues.
    """


class MonteCarloError(Exception):
    """Raised for Monte Carlo simulation failures.

    Covers: strategy not found in Registry DB, invalid strategy name,
    trade data regeneration failures, and general MC orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class TradeAnalysisError(Exception):
    """Raised for MAE/MFE trade analysis failures.

    Covers: invalid trade data, indicator configuration errors,
    persistence failures (JSON write, SQLite insert), CSV parsing
    errors, finer-resolution remapping failures, and general
    MAE/MFE orchestration errors.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class WalkForwardError(Exception):
    """Raised for walk-forward analysis failures.

    Covers: all-windows-failed scenarios where zero windows completed
    successfully, and general WFA orchestration errors that prevent
    any meaningful result from being produced.
    """

    def __init__(self, message: str) -> None:
        self.message: str = message
        super().__init__(message)


class StrategyBacktestError(Exception):
    """A strategy backtest cannot run, or one of its strategies failed."""


@dataclass(frozen=True)
class ErrorPolicy:
    """Structured IBKR error handling policy.

    Centralizes severity, retry budgets, and intended actions that were
    previously scattered across ResearchClient constants and
    execution_live.md §11 tables.
    """

    severity: TypingLiteral["fatal", "transient", "informational"]
    max_retries: int = 0
    backoff_seconds: float = 0.0
    action: str = "log"  # "log", "raise", "retry", "truncate_and_resubmit", "halt"
    alert_level: str = "INFO"  # "INFO", "WARNING", "CRITICAL"


IBKR_ERROR_POLICIES: dict[int, ErrorPolicy] = {
    # ── Data / Market Data codes (Phases 1-3) ─────────────────────────
    162: ErrorPolicy("transient", max_retries=1, backoff_seconds=60.0, action="retry"),
    321: ErrorPolicy("transient", max_retries=3, backoff_seconds=30.0, action="retry"),
    326: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),
    354: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),
    366: ErrorPolicy("informational", action="log"),
    2104: ErrorPolicy("informational", action="log"),
    2106: ErrorPolicy("informational", action="log"),
    2158: ErrorPolicy("informational", action="log"),
    2188: ErrorPolicy("informational", action="log"),  # "Up-to-the-second data requires subscription"
    # ── Execution / Order codes (Phase 4+, execution_live.md §11) ─────
    110: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    201: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),
    202: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    203: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),
    399: ErrorPolicy("transient", action="raise", alert_level="WARNING"),
    404: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    434: ErrorPolicy("transient", max_retries=1, action="truncate_and_resubmit", alert_level="WARNING"),
    10147: ErrorPolicy("fatal", action="halt", alert_level="CRITICAL"),
    # A cancel request that came too late: the order has already ended or is being cancelled.
    135: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    136: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    161: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    10148: ErrorPolicy("informational", action="log", alert_level="WARNING"),
    # ── TWS's own link to IBKR. Our connection to TWS stays up. ───────
    1100: ErrorPolicy("transient", action="log", alert_level="CRITICAL"),  # lost
    1101: ErrorPolicy("informational", action="log", alert_level="WARNING"),  # restored, data requests lost
    1102: ErrorPolicy("informational", action="log", alert_level="WARNING"),  # restored, data requests kept
    # ── Connection codes (Phase 4, ibapi internal) ────────────────────────
    502: ErrorPolicy("fatal", action="raise", alert_level="CRITICAL"),  # "Couldn't connect to TWS"
}


# Backward-compatible flat severity dict derived from the structured policies.
IBKR_ERROR_CLASSIFICATION: dict[int, str] = {code: policy.severity for code, policy in IBKR_ERROR_POLICIES.items()}
