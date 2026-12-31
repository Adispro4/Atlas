"""Cross-dataset strategy stress testing (Feature 3.6).

Provides Pydantic models for stress test input/output definitions,
module-level validation helpers for strategy names, symbols, bar sizes,
and date ranges, and the StressTestRunner orchestrator class.

All validation failures raise StressTestError from src.core.errors.
"""

import json
import logging
import re
import sqlite3
import uuid
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pandas as pd
from numpy.typing import NDArray
from pydantic import BaseModel, Field, field_validator, model_validator

from src.backtest.metrics import MetricsCalculator
from src.backtest.vectorbt_screener import VectorbtAdapter
from src.core.config import SystemConfig
from src.core.const import BAR_SIZE_MINUTES, NAME_MAX_LENGTH, NAME_PATTERN, SYMBOL_PATTERN, VALID_BAR_SIZES
from src.core.errors import DataNotAvailableError, StressTestError
from src.data.historical.parquet_store import ParquetStore


__all__: list[str] = [
    "StressScenario",
    "StressTestResult",
    "StressTestRunner",
    "validate_bar_size",
    "validate_date_range",
    "validate_strategy_name",
    "validate_symbol",
]


# ─── Module-Level Constants ──────────────────────────────────────────────────

_STRATEGY_NAME_PATTERN = NAME_PATTERN
"""Backward-compatible alias — canonical constant is ``NAME_PATTERN`` in ``src.core.const``."""

_SYMBOL_PATTERN = SYMBOL_PATTERN
"""Backward-compatible alias — canonical constant is ``SYMBOL_PATTERN`` in ``src.core.const``."""

_SCENARIO_NAME_PATTERN: re.Pattern[str] = re.compile(r"^[a-zA-Z0-9_ -]{1,128}$")
"""Named scenario pattern: alphanumeric, underscores, hyphens, spaces. 1-128 chars."""

_ALLOWED_STATUSES: frozenset[str] = frozenset({"evaluated", "agent_review"})
"""Registry DB statuses eligible for stress testing."""

_MAX_SCENARIOS: int = 50
"""Maximum number of scenarios permitted in a single run_scenarios() invocation."""


# ─── Validation Helpers ──────────────────────────────────────────────────────


def validate_strategy_name(name: str) -> None:
    """Validate strategy name against the canonical pattern.

    Parameters
    ----------
    name : str
        Strategy name to validate.

    Raises
    ------
    StressTestError
        If name does not match ``^[a-z][a-z0-9_]*$`` or exceeds 64 chars.
    """
    if not NAME_PATTERN.match(name) or len(name) > NAME_MAX_LENGTH:
        raise StressTestError(
            f"Invalid strategy name '{name}'. Must match pattern: {NAME_PATTERN.pattern} (max {NAME_MAX_LENGTH} chars)"
        )


def validate_symbol(symbol: str) -> None:
    """Validate a trading symbol against the canonical SYMBOL_PATTERN.

    Parameters
    ----------
    symbol : str
        Symbol to validate (e.g., "AAPL", "BRK.B", "ES_FUT").

    Raises
    ------
    StressTestError
        If symbol does not match ``SYMBOL_PATTERN``.
    """
    if not _SYMBOL_PATTERN.match(symbol):
        raise StressTestError(f"Invalid symbol '{symbol}'. Must match pattern: {SYMBOL_PATTERN.pattern}")


def validate_bar_size(bar_size: str) -> None:
    """Validate bar_size against the IBKR-supported bar size set.

    Parameters
    ----------
    bar_size : str
        Bar size string to validate (e.g., "5 mins", "1 day").

    Raises
    ------
    StressTestError
        If bar_size is not in VALID_BAR_SIZES, listing all valid options.
    """
    if bar_size not in VALID_BAR_SIZES:
        raise StressTestError(f"Invalid bar_size '{bar_size}'. Valid options: {sorted(VALID_BAR_SIZES)}")


def validate_date_range(start_date: datetime, end_date: datetime) -> None:
    """Validate that start_date is strictly before end_date.

    Parameters
    ----------
    start_date : datetime
        Start of date range.
    end_date : datetime
        End of date range.

    Raises
    ------
    StressTestError
        If start_date >= end_date.
    """
    if start_date >= end_date:
        raise StressTestError(
            f"Start date ({start_date.isoformat()}) must be strictly before end date ({end_date.isoformat()})"
        )


# ─── Pydantic Models ─────────────────────────────────────────────────────────


class StressScenario(BaseModel):
    """Definition of a single stress test scenario (input model).

    Used by both the CLI layer (constructed from parsed arguments) and
    the programmatic API (constructed directly by callers like
    ResearchPipeline or AI agent).

    Attributes
    ----------
    name : str | None
        Optional scenario name for traceability. None for ad-hoc scenarios.
    symbol : str
        Trading symbol validated against ``^[A-Z0-9._]+$``.
    bar_size : str
        IBKR bar size string validated against VALID_BAR_SIZES.
    sec_type : str
        Security type (default "STK").
    start_date : datetime
        Start of the stress test period (inclusive).
    end_date : datetime
        End of the stress test period (inclusive).
    """

    model_config = {"frozen": True}

    name: str | None = None
    symbol: str
    bar_size: str
    sec_type: str = "STK"
    start_date: datetime
    end_date: datetime

    @field_validator("symbol")
    @classmethod
    def _validate_symbol(cls, v: str) -> str:
        if not _SYMBOL_PATTERN.match(v):
            raise ValueError(f"Invalid symbol '{v}'. Must match pattern: {SYMBOL_PATTERN.pattern}")
        return v

    @field_validator("bar_size")
    @classmethod
    def _validate_bar_size(cls, v: str) -> str:
        if v not in VALID_BAR_SIZES:
            raise ValueError(f"Invalid bar_size '{v}'. Valid options: {sorted(VALID_BAR_SIZES)}")
        return v

    @model_validator(mode="after")
    def _validate_date_order(self) -> "StressScenario":
        if self.start_date >= self.end_date:
            raise ValueError("start_date must be strictly before end_date")
        return self


class StressTestResult(BaseModel):
    """Complete result from a single stress test execution (output model).

    Produced by StressTestRunner.run_single() and returned in lists by
    run_scenarios(). Consumed by Feature 3.8 (ResearchPipeline), Feature
    7.1 (AI Agent Decision Report), and Feature 6.2 (Dashboard).

    Attributes
    ----------
    strategy_name : str
        Name of the strategy that was stress tested.
    run_id : str
        Unique UUID4 identifier for this execution.
    scenario_name : str | None
        Name of the scenario (None for ad-hoc).
    symbol : str
        Trading symbol used.
    bar_size : str
        Bar size used for simulation.
    sec_type : str
        Security type.
    start_date : str
        Start of test period (ISO 8601 UTC).
    end_date : str
        End of test period (ISO 8601 UTC).
    metrics : dict[str, float | None]
        Full metrics suite from MetricsCalculator. Values are None when
        a metric cannot be computed (e.g., zero trades).
    equity_curve_json : list[float]
        Daily equity curve snapshots (one per trading day).
    num_trades : int
        Total number of trades executed during the stress test.
    timestamp : str
        Execution timestamp (ISO 8601 UTC).
    persisted : bool
        Whether the result was successfully written to the DB.
    """

    model_config = {"frozen": True}

    strategy_name: str
    run_id: str
    scenario_name: str | None = None
    symbol: str
    bar_size: str
    sec_type: str
    start_date: str
    end_date: str
    metrics: dict[str, float | None]
    equity_curve_json: list[float] = Field(default_factory=list)
    num_trades: int = Field(ge=0)
    timestamp: str
    persisted: bool = False


# ─── StressTestRunner (Layer 2) ──────────────────────────────────────────────

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

_STRESS_TEST_TABLE_DDL: str = """
CREATE TABLE IF NOT EXISTS stress_test_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    run_id TEXT NOT NULL,
    scenario_name TEXT,
    symbol TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    equity_curve_json TEXT NOT NULL,
    num_trades INTEGER NOT NULL,
    timestamp TEXT NOT NULL,
    UNIQUE(run_id, symbol)
);
CREATE INDEX IF NOT EXISTS idx_stress_strategy ON stress_test_results(strategy_name);
CREATE INDEX IF NOT EXISTS idx_stress_run ON stress_test_results(run_id);
"""


class StressTestRunner:
    """Orchestrates cross-dataset stress testing for evaluated strategies.

    Loads strategy parameters from Registry DB, runs VectorbtAdapter simulation
    against alternate datasets, computes metrics via MetricsCalculator, and
    persists results to stress_test_results table.

    Constructor injection for all external dependencies. VectorbtAdapter and
    MetricsCalculator initialized ONCE at construction (reused across all scenarios).
    Registry DB connection opened and closed per-operation.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: ParquetStore,
        registry_db_path: Path,
        allowed_statuses: frozenset[str] | None = None,
    ) -> None:
        """Initialize runner with all dependencies.

        Parameters
        ----------
        system_config : SystemConfig
            Full system configuration (provides BacktestConfig for
            commission/slippage and StressTestConfig for named scenarios).
        parquet_store : ParquetStore
            Data access layer for OHLCV Parquet files.
        registry_db_path : Path
            Absolute path to strategy_registry.sqlite.
        allowed_statuses : frozenset[str] | None
            Registry statuses eligible for stress testing. ``None`` (the
            default) keeps the module-level ``_ALLOWED_STATUSES`` set, so every
            existing caller — including the ``research.py stress-test`` CLI —
            behaves exactly as before. The research pipeline widens this because
            it stress-tests candidates that have not yet been written to the
            registry with an eligible status.

        Raises
        ------
        StressTestError
            If registry DB path does not exist or is not a file.
        """
        if not registry_db_path.exists():
            raise StressTestError(
                f"Registry database not found at '{registry_db_path}'. "
                f"Run a parameter sweep first to create the strategy registry."
            )
        if not registry_db_path.is_file():
            raise StressTestError(f"Registry database path is not a file: '{registry_db_path}'")

        self._system_config = system_config
        self._parquet_store = parquet_store
        self._registry_db_path = registry_db_path
        self._stress_test_config = system_config.stress_test
        self._allowed_statuses: frozenset[str] = _ALLOWED_STATUSES if allowed_statuses is None else allowed_statuses

        # Build VectorbtAdapter from BacktestConfig (same as SweepEngine)
        backtest_cfg = system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get("equities", None)
        slippage_bps = float(backtest_cfg.default_slippage_bps)
        commission_rate = cost_cfg.rate if cost_cfg else 0.005
        commission_minimum = cost_cfg.minimum if cost_cfg else 1.0
        commission_maximum_pct = cost_cfg.maximum_pct if cost_cfg else 0.5

        self._adapter = VectorbtAdapter(
            slippage_bps=slippage_bps,
            commission_rate=commission_rate,
            commission_minimum=commission_minimum,
            commission_maximum_pct=commission_maximum_pct,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )
        self._metrics_calculator = MetricsCalculator()
        self._table_ensured: bool = False

        logger.info(
            "[SYSTEM.DATA] StressTestRunner initialized (registry=%s)",
            registry_db_path,
            extra=_DOMAIN,
        )

    def _load_strategy_params(self, strategy_name: str) -> tuple[dict[str, float], str, str]:
        """Load optimized parameters and metadata from Registry DB.

        Parameters
        ----------
        strategy_name : str
            Strategy name (already validated by caller).

        Returns
        -------
        tuple[dict[str, float], str, str]
            (parameters_dict, original_bar_size, source_hash)

        Raises
        ------
        StressTestError
            If strategy not found, ineligible status, or invalid parameters.
        """
        validate_strategy_name(strategy_name)

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                "SELECT strategy_name, status, optimized_parameters, metrics_json, source_hash "
                "FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            )
            row = cursor.fetchone()

            if row is None:
                # List available strategies for the error message
                cursor.execute("SELECT strategy_name FROM strategies ORDER BY strategy_name")
                available = [r[0] for r in cursor.fetchall()]
                raise StressTestError(
                    f"Strategy '{strategy_name}' not found in registry. Available strategies: {available}"
                )

            status = row["status"]
            if status not in self._allowed_statuses:
                raise StressTestError(
                    f"Strategy '{strategy_name}' has status '{status}'. "
                    f"Only strategies with status in {sorted(self._allowed_statuses)} "
                    f"are eligible for stress testing."
                )

            raw_params = row["optimized_parameters"]
            if raw_params is None:
                raise StressTestError(
                    f"Strategy '{strategy_name}' has no optimized parameters. "
                    f"Run a sweep first to generate optimized parameters."
                )

            try:
                parameters: dict[str, float] = json.loads(raw_params)
            except (json.JSONDecodeError, TypeError) as exc:
                raise StressTestError(
                    f"Strategy '{strategy_name}' has invalid optimized_parameters JSON: {exc}"
                ) from exc

            # Extract original bar_size from metrics_json metadata
            raw_metrics = row["metrics_json"]
            original_bar_size = "5 mins"  # default fallback
            if raw_metrics:
                try:
                    metrics_data = json.loads(raw_metrics)
                    if isinstance(metrics_data, dict):
                        if "bar_size" in metrics_data:
                            original_bar_size = metrics_data["bar_size"]
                        else:
                            logger.warning(
                                "Strategy '%s' metrics_json missing 'bar_size' key - using default '%s'",
                                strategy_name,
                                original_bar_size,
                                extra=_DOMAIN,
                            )
                except (json.JSONDecodeError, TypeError):
                    pass

            source_hash = row["source_hash"] or ""

            return parameters, original_bar_size, source_hash

        finally:
            if conn is not None:
                conn.close()

    def _resolve_scenario_params(
        self,
        strategy_name: str,
        bar_size: str,
        params_override: dict[str, float] | None,
    ) -> dict[str, float]:
        """Resolve the parameter set for a single stress-test run.

        Extracted from ``run_single()`` so the caller-supplied-parameters branch
        does not push that method past its configured statement budget.

        Parameters
        ----------
        strategy_name : str
            Strategy name used for the registry lookup and log context.
        bar_size : str
            Requested bar size, compared against the stored original.
        params_override : dict[str, float] | None
            Caller-supplied parameters. When not ``None`` the registry is never
            read, so no stored original bar size exists and the mismatch
            WARNING is correctly skipped.

        Returns
        -------
        dict[str, float]
            The parameter set to simulate with.

        Raises
        ------
        StressTestError
            Propagated from ``_load_strategy_params()`` when the registry read
            path is taken and the strategy is missing, ineligible, or has
            invalid stored parameters.
        """
        if params_override is not None:
            logger.debug(
                "[SYSTEM.DATA] Using caller-supplied parameters for '%s' (registry read skipped): %s",
                strategy_name,
                sorted(params_override),
                extra=_DOMAIN,
            )
            return params_override

        parameters, original_bar_size, _source_hash = self._load_strategy_params(strategy_name)

        if bar_size != original_bar_size:
            logger.warning(
                "[SYSTEM.DATA] Bar size override: using '%s' instead of original '%s'. "
                "Cross-timeframe results may not be directly comparable.",
                bar_size,
                original_bar_size,
                extra=_DOMAIN,
            )

        return parameters

    def _validate_data_availability(self, scenarios: list[StressScenario]) -> None:
        """Batch-check all scenarios for data availability.

        Checks ParquetStore for each (symbol, bar_size, sec_type) combination
        and verifies the date range is fully covered.

        Parameters
        ----------
        scenarios : list[StressScenario]
            Scenarios to validate.

        Raises
        ------
        DataNotAvailableError
            If any requested data is unavailable (reports ALL missing at once).
        """
        missing_entries: list[dict[str, str]] = []

        for scenario in scenarios:
            available_range = self._parquet_store.get_existing_range(
                symbol=scenario.symbol,
                sec_type=scenario.sec_type,
                bar_size=scenario.bar_size,
            )

            if available_range is None:
                # No data at all for this symbol/bar_size
                missing_entries.append(
                    {
                        "symbol": scenario.symbol,
                        "bar_size": scenario.bar_size,
                        "requested_start": scenario.start_date.isoformat(),
                        "requested_end": scenario.end_date.isoformat(),
                        "available_start": "",
                        "available_end": "",
                        "download_command": (
                            f"research.py download --symbols {scenario.symbol} "
                            f'--bar-size "{scenario.bar_size}" --sec-type {scenario.sec_type} '
                            f"--start {scenario.start_date.strftime('%Y%m%d')} "
                            f"--end {scenario.end_date.strftime('%Y%m%d')}"
                        ),
                    }
                )
            else:
                data_start, data_end = available_range
                # Check if requested range is fully covered
                # Make both sides tz-naive for comparison if needed
                req_start = (
                    scenario.start_date.replace(tzinfo=None) if scenario.start_date.tzinfo else scenario.start_date
                )
                req_end = scenario.end_date.replace(tzinfo=None) if scenario.end_date.tzinfo else scenario.end_date
                avail_start = data_start.replace(tzinfo=None) if data_start.tzinfo else data_start
                avail_end = data_end.replace(tzinfo=None) if data_end.tzinfo else data_end

                if req_start < avail_start or req_end > avail_end:
                    missing_entries.append(
                        {
                            "symbol": scenario.symbol,
                            "bar_size": scenario.bar_size,
                            "requested_start": scenario.start_date.isoformat(),
                            "requested_end": scenario.end_date.isoformat(),
                            "available_start": data_start.isoformat(),
                            "available_end": data_end.isoformat(),
                            "download_command": (
                                f"research.py download --symbols {scenario.symbol} "
                                f'--bar-size "{scenario.bar_size}" --sec-type {scenario.sec_type} '
                                f"--start {scenario.start_date.strftime('%Y%m%d')} "
                                f"--end {scenario.end_date.strftime('%Y%m%d')}"
                            ),
                        }
                    )

        if missing_entries:
            raise DataNotAvailableError(
                f"Data unavailable for {len(missing_entries)} scenario(s). "
                f"Download the required data before running stress tests.",
                missing_symbols=missing_entries,
            )

    def _execute_simulation(
        self,
        strategy_class: type,
        parameters: dict[str, float],
        price_data: dict[str, NDArray[np.float64]],
        bar_size: str,  # noqa: ARG002
    ) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, NDArray[np.float64] | None]:
        """Run VectorbtAdapter with single-point parameter grid.

        Parameters
        ----------
        strategy_class : type
            Strategy class with parameter_space attribute.
        parameters : dict[str, float]
            Fixed optimal parameters (single point, no search).
        price_data : dict[str, np.ndarray]
            OHLCV arrays from ParquetStore.
        bar_size : str
            Bar size for metrics computation.

        Returns
        -------
        tuple[np.ndarray, np.ndarray | None, np.ndarray | None]
            (equity_curve_1d, trade_pnls_1d, trade_records)
        """
        from src.backtest.parameter_sweep import ParameterSpace

        # Extract parameter space from strategy class
        raw_space = getattr(strategy_class, "parameter_space", None)
        if raw_space is None:
            raise StressTestError(
                f"Strategy class '{getattr(strategy_class, '__name__', 'unknown')}' has no 'parameter_space' attribute."
            )

        if isinstance(raw_space, ParameterSpace):
            parameter_space = raw_space
        elif isinstance(raw_space, dict):
            parameter_space = ParameterSpace.model_validate(raw_space)
        else:
            raise StressTestError(
                f"Strategy parameter_space must be ParameterSpace or dict, got {type(raw_space).__name__}"
            )

        # Single-point parameter grid
        param_grid = [parameters]

        # Update adapter cost model based on sec_type if needed
        equity_curves, trade_pnls_list, trade_records_list = self._adapter.execute_vectorized(
            price_data,
            param_grid,
            parameter_space.indicators,
            parameter_space.entry_rule,
            parameter_space.exit_rule,
            short_entry_rule=parameter_space.short_entry_rule,
            short_exit_rule=parameter_space.short_exit_rule,
        )

        # Extract single-column results (single-point grid → column 0)
        if equity_curves.shape[1] == 0:
            return np.array([100000.0], dtype=np.float64), None, None

        equity_curve_1d = equity_curves[:, 0]
        trade_pnls = trade_pnls_list[0] if trade_pnls_list else None
        trade_records = trade_records_list[0] if trade_records_list else None

        return equity_curve_1d, trade_pnls, trade_records

    def _compute_equity_curve_summary(self, equity_curve: NDArray[np.float64], bar_size: str) -> list[float]:
        """Downsample equity curve to daily snapshots.

        For ``"1 day"`` bar data, returns the full equity curve as-is (1:1).
        For intraday bar sizes, takes the last bar of each trading day.
        Max ~500 values for a 2-year test.

        Parameters
        ----------
        equity_curve : np.ndarray
            Full equity curve from simulation.
        bar_size : str
            Bar size used in the simulation.

        Returns
        -------
        list[float]
            Daily equity snapshots.
        """
        if len(equity_curve) == 0:
            return []

        # For daily bars, return as-is (one bar = one trading day)
        if bar_size in ("1 day", "1 week", "1 month"):
            return [float(v) for v in equity_curve]

        # For intraday: compute bars_per_day and take last bar of each day
        bar_minutes = self._bar_size_to_minutes(bar_size)
        trading_minutes_per_day = 390.0  # 6.5 hours RTH
        bars_per_day = max(1, int(trading_minutes_per_day / bar_minutes))

        # Take last bar of each trading day
        daily_snapshots: list[float] = [
            float(equity_curve[i]) for i in range(bars_per_day - 1, len(equity_curve), bars_per_day)
        ]

        # Always include the final bar if not already captured
        if not daily_snapshots or daily_snapshots[-1] != float(equity_curve[-1]):
            daily_snapshots.append(float(equity_curve[-1]))

        return daily_snapshots

    def _ensure_table(self, conn: sqlite3.Connection) -> None:
        """Create stress_test_results table if it doesn't exist.

        Called once per StressTestRunner lifetime (cached via _table_ensured flag).
        """
        if not self._table_ensured:
            conn.executescript(_STRESS_TEST_TABLE_DDL)
            self._table_ensured = True

    def _persist_result(self, result: StressTestResult) -> bool:
        """Write result to stress_test_results table.

        Parameters
        ----------
        result : StressTestResult
            Complete result to persist.

        Returns
        -------
        bool
            True if persisted successfully, False on SQLite error.
        """
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            self._ensure_table(conn)

            with conn:
                conn.execute(
                    """INSERT INTO stress_test_results
                       (strategy_name, run_id, scenario_name, symbol, bar_size,
                        sec_type, start_date, end_date, metrics_json,
                        equity_curve_json, num_trades, timestamp)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        result.strategy_name,
                        result.run_id,
                        result.scenario_name,
                        result.symbol,
                        result.bar_size,
                        result.sec_type,
                        result.start_date,
                        result.end_date,
                        json.dumps(result.metrics),
                        json.dumps(result.equity_curve_json),
                        result.num_trades,
                        result.timestamp,
                    ),
                )
            return True

        except sqlite3.Error as exc:
            logger.error(
                "[SYSTEM.DATA] Failed to persist stress test result for %s/%s: %s",
                result.strategy_name,
                result.symbol,
                exc,
                extra=_DOMAIN,
            )
            return False

        finally:
            if conn is not None:
                conn.close()

    # Suppression justification (tech_constraints §8 requires one for any
    # inline directive): the pipeline integration mandates a STRICTLY ADDITIVE,
    # default-preserving signature so that no existing caller changes. Adding
    # the 9th parameter (`params_override`) therefore cannot be avoided by
    # collapsing or reordering the existing eight, each of which is a genuine
    # independent input to a single stress-test run. The companion PLR0915
    # statement-budget violation was resolved properly rather than suppressed,
    # by extracting `_resolve_scenario_params()`.
    def run_single(  # noqa: PLR0913
        self,
        strategy_class: type,
        symbol: str,
        bar_size: str,
        sec_type: str,
        start_date: datetime,
        end_date: datetime,
        scenario_name: str | None = None,
        persist: bool = True,
        params_override: dict[str, float] | None = None,
    ) -> StressTestResult:
        """Execute one stress test scenario.

        Core workhorse method. Loads data, runs simulation, computes metrics,
        optionally persists.

        Parameters
        ----------
        strategy_class : type
            Strategy class to test.
        symbol : str
            Trading symbol.
        bar_size : str
            IBKR bar size string.
        sec_type : str
            Security type.
        start_date : datetime
            Start of stress test period.
        end_date : datetime
            End of stress test period.
        scenario_name : str | None
            Optional scenario name for traceability.
        persist : bool
            Whether to write to DB. Default True.
        params_override : dict[str, float] | None
            Caller-supplied strategy parameters. ``None`` (the default) keeps
            the existing behaviour of reading ``optimized_parameters`` from the
            registry. When supplied, the registry read is skipped entirely —
            which is what lets the research pipeline stress-test a sweep
            candidate that has no registry row yet. The bar-size-mismatch
            WARNING is also skipped, because there is no stored original bar
            size to compare against.

        Returns
        -------
        StressTestResult
            Complete result with metrics and equity curve.

        Raises
        ------
        StressTestError
            If simulation produces an unexpected internal error.
        DataNotAvailableError
            If Parquet data does not exist or has insufficient coverage.
        """
        validate_symbol(symbol)
        validate_bar_size(bar_size)

        # Load strategy params
        strategy_name = getattr(strategy_class, "name", None)
        if not isinstance(strategy_name, str):
            strategy_name = str(getattr(strategy_class, "__name__", "unknown"))

        parameters = self._resolve_scenario_params(strategy_name, bar_size, params_override)

        # Generate run metadata
        run_id = str(uuid.uuid4())
        timestamp = datetime.now(tz=UTC).isoformat()

        logger.info(
            "[SYSTEM.DATA] Stress test started: strategy=%s, symbol=%s, bar_size=%s, period=%s to %s, scenario=%s",
            strategy_name,
            symbol,
            bar_size,
            start_date.isoformat(),
            end_date.isoformat(),
            scenario_name or "ad-hoc",
            extra=_DOMAIN,
        )

        # Load data from ParquetStore
        df = self._parquet_store.read(symbol=symbol, sec_type=sec_type, bar_size=bar_size)
        if df is None:
            raise DataNotAvailableError(
                f"No data available for {symbol} ({bar_size})",
                missing_symbols=[
                    {
                        "symbol": symbol,
                        "bar_size": bar_size,
                        "requested_start": start_date.isoformat(),
                        "requested_end": end_date.isoformat(),
                        "available_start": "",
                        "available_end": "",
                        "download_command": (
                            f"research.py download --symbols {symbol} "
                            f'--bar-size "{bar_size}" --sec-type {sec_type} '
                            f"--start {start_date.strftime('%Y%m%d')} "
                            f"--end {end_date.strftime('%Y%m%d')}"
                        ),
                    }
                ],
            )

        # Slice to requested date range
        start_ts = pd.Timestamp(start_date) if start_date.tzinfo else pd.Timestamp(start_date).tz_localize("UTC")
        end_ts = pd.Timestamp(end_date) if end_date.tzinfo else pd.Timestamp(end_date).tz_localize("UTC")
        df_sliced = df.loc[start_ts:end_ts]

        if len(df_sliced) == 0:
            # Zero bars in range — produce zero-trade result
            logger.warning(
                "[SYSTEM.DATA] Strategy produced zero trades in %s (no bars in range %s to %s)",
                scenario_name or f"{symbol}/{bar_size}",
                start_date.isoformat(),
                end_date.isoformat(),
                extra=_DOMAIN,
            )
            result = StressTestResult(
                strategy_name=strategy_name,
                run_id=run_id,
                scenario_name=scenario_name,
                symbol=symbol,
                bar_size=bar_size,
                sec_type=sec_type,
                start_date=start_date.isoformat(),
                end_date=end_date.isoformat(),
                metrics={},
                equity_curve_json=[],
                num_trades=0,
                timestamp=timestamp,
                persisted=False,
            )
            if persist:
                persisted = self._persist_result(result)
                result = result.model_copy(update={"persisted": persisted})
            return result

        # Convert to price_data dict
        price_data: dict[str, NDArray[np.float64]] = {
            "open": df_sliced["open"].to_numpy(dtype=np.float64),
            "high": df_sliced["high"].to_numpy(dtype=np.float64),
            "low": df_sliced["low"].to_numpy(dtype=np.float64),
            "close": df_sliced["close"].to_numpy(dtype=np.float64),
            "volume": df_sliced["volume"].to_numpy(dtype=np.float64),
        }

        # Execute simulation
        try:
            equity_curve, trade_pnls, trade_records = self._execute_simulation(
                strategy_class, parameters, price_data, bar_size
            )
        except StressTestError:
            raise
        except Exception as exc:
            raise StressTestError(f"Simulation failed for {strategy_name}/{symbol}: {exc}") from exc

        # Compute metrics
        bar_duration_minutes = self._bar_size_to_minutes(bar_size)
        num_trades = len(trade_pnls) if trade_pnls is not None else 0

        if num_trades == 0:
            logger.warning(
                "[SYSTEM.DATA] Strategy produced zero trades in %s",
                scenario_name or f"{symbol}/{bar_size}",
                extra=_DOMAIN,
            )
            metrics: dict[str, float | None] = {}
        else:
            raw_metrics = self._metrics_calculator.compute_all(
                equity_curve,
                trade_pnls,
                trade_records,
                bar_duration_minutes,
                close=price_data["close"],
            )
            metrics = self._sanitize_metrics(raw_metrics)

        # Compute equity curve summary
        equity_curve_json = self._compute_equity_curve_summary(equity_curve, bar_size)

        result = StressTestResult(
            strategy_name=strategy_name,
            run_id=run_id,
            scenario_name=scenario_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            metrics=metrics,
            equity_curve_json=equity_curve_json,
            num_trades=num_trades,
            timestamp=timestamp,
            persisted=False,
        )

        if persist:
            persisted = self._persist_result(result)
            result = result.model_copy(update={"persisted": persisted})

        logger.info(
            "[SYSTEM.DATA] Stress test completed: strategy=%s, symbol=%s, num_trades=%d, sharpe=%s, max_dd=%s",
            strategy_name,
            symbol,
            num_trades,
            metrics.get("sharpe", "N/A"),
            metrics.get("max_drawdown", "N/A"),
            extra=_DOMAIN,
        )

        return result

    def run_scenarios(
        self,
        strategy_class: type,
        scenarios: list[StressScenario],
        persist: bool = True,
        params_override: dict[str, float] | None = None,
    ) -> list[StressTestResult]:
        """Execute multiple stress test scenarios programmatically.

        Agent-compatible: no stdout, no sys.exit(), no interactive prompts.
        Validates ALL data availability before starting any simulation.

        Parameters
        ----------
        strategy_class : type
            The strategy class (not instance).
        scenarios : list[StressScenario]
            List of scenario definitions to execute.
        persist : bool
            Whether to write results to the DB. Default True.
        params_override : dict[str, float] | None
            Caller-supplied strategy parameters forwarded to every scenario.
            ``None`` (the default) preserves the existing behaviour: eligibility
            is verified against the registry up front and each scenario reads
            its own parameters. When supplied, the up-front registry read is
            skipped too — a candidate with no registry row would otherwise fail
            the eligibility check before any simulation ran.

        Returns
        -------
        list[StressTestResult]
            One result per scenario (same order as input). Failed scenarios
            get empty-metrics results (never skipped).

        Raises
        ------
        StressTestError
            If scenarios list is empty or exceeds 50 entries, or strategy
            not found/ineligible in registry.
        DataNotAvailableError
            If any requested (symbol, bar_size) data is unavailable.
        """
        if not scenarios:
            raise StressTestError("Scenarios list must not be empty.")

        if len(scenarios) > _MAX_SCENARIOS:
            raise StressTestError(f"Scenario count ({len(scenarios)}) exceeds maximum of {_MAX_SCENARIOS}.")

        # Validate strategy exists and is eligible (fail-fast before data check).
        # Skipped when the caller supplies parameters: there may be no registry
        # row yet, and the eligibility gate would reject the run before any
        # simulation started.
        strategy_name = getattr(strategy_class, "name", None)
        if not isinstance(strategy_name, str):
            strategy_name = str(getattr(strategy_class, "__name__", "unknown"))
        if params_override is None:
            self._load_strategy_params(strategy_name)

        # Validate ALL data availability before starting any simulation
        self._validate_data_availability(scenarios)

        # Execute each scenario with per-scenario error isolation
        results: list[StressTestResult] = []
        for scenario in scenarios:
            try:
                result = self.run_single(
                    strategy_class=strategy_class,
                    symbol=scenario.symbol,
                    bar_size=scenario.bar_size,
                    sec_type=scenario.sec_type,
                    start_date=scenario.start_date,
                    end_date=scenario.end_date,
                    scenario_name=scenario.name,
                    persist=persist,
                    params_override=params_override,
                )
                results.append(result)
            except StressTestError as exc:
                logger.error(
                    "[SYSTEM.DATA] Stress test scenario failed: %s/%s (%s): %s",
                    strategy_name,
                    scenario.symbol,
                    scenario.name or "ad-hoc",
                    exc.message,
                    extra=_DOMAIN,
                )
                # Produce empty-metrics result for failed scenarios
                failed_result = StressTestResult(
                    strategy_name=strategy_name,
                    run_id=str(uuid.uuid4()),
                    scenario_name=scenario.name,
                    symbol=scenario.symbol,
                    bar_size=scenario.bar_size,
                    sec_type=scenario.sec_type,
                    start_date=scenario.start_date.isoformat(),
                    end_date=scenario.end_date.isoformat(),
                    metrics={},
                    equity_curve_json=[],
                    num_trades=0,
                    timestamp=datetime.now(tz=UTC).isoformat(),
                    persisted=False,
                )
                results.append(failed_result)

        return results

    def compare_results(
        self,
        strategy_name: str,
        symbols: list[str] | None = None,
        scenario_names: list[str] | None = None,
        limit: int = 100,
    ) -> list[StressTestResult]:
        """Query persisted results for comparison display.

        Parameters
        ----------
        strategy_name : str
            Strategy to query results for.
        symbols : list[str] | None
            Optional filter by symbol(s).
        scenario_names : list[str] | None
            Optional filter by scenario name(s).
        limit : int
            Maximum results to return (default 100).

        Returns
        -------
        list[StressTestResult]
            Matching results ordered by timestamp descending.
        """
        validate_strategy_name(strategy_name)

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.row_factory = sqlite3.Row

            query = "SELECT * FROM stress_test_results WHERE strategy_name = ?"
            params: list[str | int] = [strategy_name]

            if symbols:
                placeholders = ",".join("?" for _ in symbols)
                query += f" AND symbol IN ({placeholders})"
                params.extend(symbols)

            if scenario_names:
                placeholders = ",".join("?" for _ in scenario_names)
                query += f" AND scenario_name IN ({placeholders})"
                params.extend(scenario_names)

            query += " ORDER BY timestamp DESC LIMIT ?"
            params.append(limit)

            cursor = conn.cursor()
            cursor.execute(query, params)
            rows = cursor.fetchall()

            results: list[StressTestResult] = []
            for row in rows:
                metrics_raw = row["metrics_json"]
                equity_raw = row["equity_curve_json"]

                try:
                    metrics = json.loads(metrics_raw) if metrics_raw else {}
                except (json.JSONDecodeError, TypeError):
                    metrics = {}

                try:
                    equity_curve = json.loads(equity_raw) if equity_raw else []
                except (json.JSONDecodeError, TypeError):
                    equity_curve = []

                results.append(
                    StressTestResult(
                        strategy_name=row["strategy_name"],
                        run_id=row["run_id"],
                        scenario_name=row["scenario_name"],
                        symbol=row["symbol"],
                        bar_size=row["bar_size"],
                        sec_type=row["sec_type"],
                        start_date=row["start_date"],
                        end_date=row["end_date"],
                        metrics=metrics,
                        equity_curve_json=equity_curve,
                        num_trades=row["num_trades"],
                        timestamp=row["timestamp"],
                        persisted=True,
                    )
                )

            return results

        except sqlite3.OperationalError:
            # Table doesn't exist yet — no results to return
            return []

        finally:
            if conn is not None:
                conn.close()

    def _get_original_oos_metrics(self, strategy_name: str) -> dict[str, float | None]:
        """Load original OOS metrics from strategies table for comparison baseline.

        Parameters
        ----------
        strategy_name : str
            Strategy name to look up.

        Returns
        -------
        dict[str, float | None]
            OOS metrics dict, or empty dict if unavailable.
        """
        validate_strategy_name(strategy_name)

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.row_factory = sqlite3.Row
            cursor = conn.cursor()

            cursor.execute(
                "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            )
            row = cursor.fetchone()

            if row is None:
                return {}

            raw_metrics = row["metrics_json"]
            if not raw_metrics:
                return {}

            try:
                metrics_data = json.loads(raw_metrics)
            except (json.JSONDecodeError, TypeError):
                return {}

            # Extract OOS metrics from structured format (Req 5.1-5.4)
            if isinstance(metrics_data, dict):
                if "oos_metrics" in metrics_data:
                    oos_sub = metrics_data["oos_metrics"]
                    return (
                        {k: v for k, v in oos_sub.items() if isinstance(v, int | float) or v is None}
                        if isinstance(oos_sub, dict)
                        else {}
                    )

                # Structured key absent from a valid dict - log WARNING (Req 5.3)
                logger.warning(
                    "Strategy '%s' metrics_json missing 'oos_metrics' key - returning empty baseline",
                    strategy_name,
                    extra=_DOMAIN,
                )
                return {}

            return {}

        finally:
            if conn is not None:
                conn.close()

    @staticmethod
    def _sanitize_metrics(metrics: dict[str, float]) -> dict[str, float | None]:
        """Convert NaN values to None for JSON serialization compatibility."""
        sanitized: dict[str, float | None] = {}
        for key, value in metrics.items():
            if isinstance(value, float) and (np.isnan(value) or np.isinf(value)):
                sanitized[key] = None
            else:
                sanitized[key] = value
        return sanitized

    @staticmethod
    def _bar_size_to_minutes(bar_size: str) -> float:
        """Convert IBKR bar size string to minutes.

        Delegates to the shared ``BAR_SIZE_MINUTES`` constant in
        ``src.core.const``.  Retained as a method for backward-compatible
        call sites within this class.
        """
        return BAR_SIZE_MINUTES.get(bar_size, 5.0)
