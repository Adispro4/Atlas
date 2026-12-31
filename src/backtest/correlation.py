"""Correlation & Portfolio Fit Analysis (Feature 3.9).

Standalone ``CorrelationAnalyzer`` class that computes Pearson correlation
coefficients on daily log-returns between a candidate strategy's equity
curve and (a) benchmark ETF proxies and (b) all registered strategies
matching a status filter.  Supports three computation modes — ``"oos"``,
``"full"``, ``"both"`` — with a configurable ``classification_basis``
controlling which set drives hard classification decisions.

**Module boundary rules**:
- No imports from ``src/live/``, ``src/dashboard/``, ``src/notifications/``.
- No ``print()``, ``sys.exit()``, or ``input()`` calls.
- plotly imported at function scope only (deferred, never at module level).
- All SQL parameterised with ``?`` placeholders — no f-string/``%``/``.format()``.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

from src.core.config import BenchmarkSymbolConfig, SystemConfig
from src.core.const import BAR_SIZE_MINUTES, RTH_MINUTES_PER_DAY
from src.core.errors import CorrelationError


logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


if TYPE_CHECKING:
    from numpy.typing import NDArray


# ─── Pydantic Result Models ──────────────────────────────────────────────────


class BenchmarkCorrelation(BaseModel):
    """Correlation between a strategy and a single benchmark index."""

    model_config = {"strict": True, "frozen": True}

    benchmark_name: str = Field(min_length=1, max_length=64)
    benchmark_symbol: str = Field(min_length=1, max_length=16, pattern=r"^[A-Z][A-Z0-9._]*$")
    correlation: float | None = Field(default=None, ge=-1.0, le=1.0)
    interpretation: str = Field(min_length=1, max_length=256)


class StrategyCorrelation(BaseModel):
    """Correlation between a candidate strategy and a comparison strategy."""

    model_config = {"strict": True, "frozen": True}

    strategy_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    status: str
    correlation: float | None = Field(default=None, ge=-1.0, le=1.0)
    is_redundant: bool
    is_diversifying: bool
    replacement_candidate: bool

    @model_validator(mode="after")
    def _none_correlation_must_be_all_false(self) -> StrategyCorrelation:
        if self.correlation is None and (self.is_redundant or self.is_diversifying or self.replacement_candidate):
            raise ValueError(
                "When correlation is None, is_redundant, is_diversifying, and replacement_candidate must all be False"
            )
        return self


class BenchmarkCorrelationResult(BaseModel):
    """Result container for benchmark correlation analysis."""

    model_config = {"strict": True, "frozen": True}

    correlations: list[BenchmarkCorrelation]
    period_start: str  # YYYY-MM-DD
    period_end: str  # YYYY-MM-DD


class StrategyCorrelationResult(BaseModel):
    """Result container for strategy-to-strategy correlation analysis."""

    model_config = {"strict": True, "frozen": True}

    correlations: list[StrategyCorrelation]
    period_start: str  # YYYY-MM-DD
    period_end: str  # YYYY-MM-DD


class FullCorrelationResult(BaseModel):
    """Combined benchmark + strategy correlation with dual-mode fields.

    Lists for non-computed modes default to empty lists.  Classification
    flags (``highest_correlation``, ``best_diversifier``,
    ``replacement_suggestions``) are derived exclusively from the
    ``classification_basis`` set.
    """

    model_config = {"strict": True, "frozen": True}

    oos_benchmark_correlations: list[BenchmarkCorrelation] = Field(default_factory=list)
    full_benchmark_correlations: list[BenchmarkCorrelation] = Field(default_factory=list)
    oos_strategy_correlations: list[StrategyCorrelation] = Field(default_factory=list)
    full_strategy_correlations: list[StrategyCorrelation] = Field(default_factory=list)
    highest_correlation: StrategyCorrelation | None
    best_diversifier: bool
    replacement_suggestions: list[str] = Field(default_factory=list, max_length=50)
    classification_basis: str  # "oos" | "full"
    mode: str  # "oos" | "full" | "both"
    period_start: str  # YYYY-MM-DD
    period_end: str  # YYYY-MM-DD
    timestamp: str  # YYYY-MM-DDTHH:MM:SSZ


# ─── Module-Level Stateless Helpers ──────────────────────────────────────────


def _compute_log_returns(values: NDArray[np.float64]) -> NDArray[np.float64]:
    """Compute daily log-returns from an equity curve.

    Parameters
    ----------
    values : NDArray[np.float64]
        1-D float64 array with at least 2 elements.  All values must be
        positive and finite.

    Returns
    -------
    np.ndarray
        Log-return array of length ``len(values) - 1``.  Any NaN/inf
        values produced by edge-case arithmetic are replaced with
        ``np.nan`` and then filtered out (EC-5).

    Raises
    ------
    ValueError
        If any value is zero, negative, or non-finite.
    """
    if values.ndim != 1:
        raise ValueError(f"Expected 1-D array, got {values.ndim}-D")
    if len(values) < 2:  # noqa: PLR2004
        raise ValueError(f"Need at least 2 values for log-returns, got {len(values)}")
    if not np.all(np.isfinite(values)):
        raise ValueError("All values must be finite (no NaN or Inf)")
    if np.any(values <= 0.0):
        raise ValueError("All values must be positive (> 0) for log-return computation")

    ratios = values[1:] / values[:-1]
    log_returns = np.log(ratios)

    # EC-5: replace any NaN/inf with np.nan, then filter
    bad_mask = ~np.isfinite(log_returns)
    if np.any(bad_mask):
        log_returns[bad_mask] = np.nan
        finite_mask = np.isfinite(log_returns)
        log_returns = log_returns[finite_mask]

    return log_returns


def _align_and_correlate(
    returns_a: NDArray[np.float64],
    dates_a: NDArray[np.float64],
    returns_b: NDArray[np.float64],
    dates_b: NDArray[np.float64],
) -> float | None:
    """Align two return series by date intersection and compute Pearson r.

    Parameters
    ----------
    returns_a, returns_b : NDArray[np.float64]
        1-D float64 log-return arrays.
    dates_a, dates_b : NDArray[np.float64]
        1-D arrays of dates corresponding to the returns.  Must be the
        same length as their respective return arrays.

    Returns
    -------
    float | None
        Pearson correlation coefficient in ``[-1.0, 1.0]``, or ``None``
        if fewer than 20 overlapping observations exist after alignment.
    """
    min_overlap: int = 20

    common_dates, idx_a, idx_b = np.intersect1d(dates_a, dates_b, return_indices=True)

    if len(common_dates) < min_overlap:
        logger.warning(
            "Insufficient overlap for correlation: %d observations (need %d)",
            len(common_dates),
            min_overlap,
            extra=_DOMAIN,
        )
        return None

    aligned_a = returns_a[idx_a]
    aligned_b = returns_b[idx_b]

    # Guard against constant series (std == 0) which produces NaN correlation
    if np.std(aligned_a) == 0.0 or np.std(aligned_b) == 0.0:
        logger.warning(
            "Constant return series detected — correlation undefined, returning None",
            extra=_DOMAIN,
        )
        return None

    corr_matrix = np.corrcoef(aligned_a, aligned_b)
    r = float(corr_matrix[0, 1])

    # Clamp to [-1.0, 1.0] to guard against floating-point rounding
    r = max(-1.0, min(1.0, r))

    if not math.isfinite(r):
        logger.warning(
            "Non-finite correlation produced (NaN/Inf), returning None",
            extra=_DOMAIN,
        )
        return None

    return r


def _downsample_to_daily(equity_curve: NDArray[np.float64], bar_size: str) -> NDArray[np.float64]:
    """Downsample an intraday equity curve to daily resolution.

    Selects the last equity value per trading day.  Daily bar sizes
    (``"1 day"``) pass through as-is without downsampling.

    Parameters
    ----------
    equity_curve : NDArray[np.float64]
        1-D float64 equity curve array.
    bar_size : str
        IBKR bar size string (e.g. ``"5 mins"``, ``"1 day"``).

    Returns
    -------
    np.ndarray
        Daily-resolution equity curve.
    """
    bar_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)

    # Daily or longer → passthrough
    if bar_minutes >= RTH_MINUTES_PER_DAY:
        return equity_curve

    bars_per_day = max(1, int(RTH_MINUTES_PER_DAY / bar_minutes))

    # Select the last bar of each trading day
    indices = np.arange(bars_per_day - 1, len(equity_curve), bars_per_day)
    daily = equity_curve[indices]

    # If the last trading day is incomplete, include its final bar
    if len(equity_curve) > 0 and (len(indices) == 0 or indices[-1] != len(equity_curve) - 1):
        daily = np.append(daily, equity_curve[-1])

    return daily  # type: ignore[no-any-return]


def _classify_correlation(
    correlation: float | None,
    candidate_sharpe: float | None,
    comparison_sharpe: float | None,
    redundancy_floor: float,
    diversification_ceiling: float,
) -> tuple[bool, bool, bool]:
    """Classify a correlation value into redundancy/diversification flags.

    Parameters
    ----------
    correlation : float | None
        Pearson r.  ``None`` → all flags ``False``.
    candidate_sharpe, comparison_sharpe : float | None
        OOS Sharpe ratios.  Both must be non-None for replacement check.
    redundancy_floor : float
        Absolute correlation above this → redundant (e.g. 0.70).
    diversification_ceiling : float
        Absolute correlation below this → diversifying (e.g. 0.20).

    Returns
    -------
    tuple[bool, bool, bool]
        ``(is_redundant, is_diversifying, replacement_candidate)``
    """
    if correlation is None:
        return (False, False, False)

    abs_r = abs(correlation)
    is_redundant = abs_r > redundancy_floor
    is_diversifying = abs_r < diversification_ceiling

    replacement_candidate = False
    if is_redundant and candidate_sharpe is not None and comparison_sharpe is not None:
        replacement_candidate = candidate_sharpe > comparison_sharpe

    return (is_redundant, is_diversifying, replacement_candidate)


def _interpret_correlation(r: float | None, benchmark_name: str) -> str:
    """Generate a human-readable interpretation of a correlation value."""
    if r is None:
        return f"No data available for {benchmark_name}"

    _strong_threshold = 0.70
    _moderate_threshold = 0.40
    _weak_threshold = 0.20

    abs_r = abs(r)
    direction = "positive" if r >= 0 else "negative"

    if abs_r >= _strong_threshold:
        strength = "strong"
    elif abs_r >= _moderate_threshold:
        strength = "moderate"
    elif abs_r >= _weak_threshold:
        strength = "weak"
    else:
        return f"Negligible correlation with {benchmark_name} (r={r:.4f})"

    return f"{strength.capitalize()} {direction} correlation with {benchmark_name} (r={r:.4f})"


def _derive_oos_equity_curve(
    equity_curve: NDArray[np.float64],
    is_bar_count: int | None,
    strategy_name: str,
) -> NDArray[np.float64]:
    """Derive the OOS portion of an equity curve by slicing at ``is_bar_count``.

    Parameters
    ----------
    equity_curve : NDArray[np.float64]
        Full equity curve (1-D float64).
    is_bar_count : int | None
        Number of in-sample bars.  The OOS portion starts at this index.
    strategy_name : str
        Used for log messages only.

    Returns
    -------
    np.ndarray
        OOS slice ``equity_curve[is_bar_count:]``, or the full curve as a
        conservative fallback when ``is_bar_count`` is ``None``, ``<= 0``,
        or ``>= len(equity_curve)``.

    Notes
    -----
    If the resulting OOS slice has fewer than 2 values, it is returned
    as-is — callers handle the insufficient-data case (EC-12).
    """
    if is_bar_count is None:
        logger.warning(
            "is_bar_count is None for '%s' — using full equity curve as OOS fallback",
            strategy_name,
            extra=_DOMAIN,
        )
        return equity_curve

    if is_bar_count <= 0:
        logger.warning(
            "is_bar_count=%d for '%s' — using full equity curve as OOS fallback",
            is_bar_count,
            strategy_name,
            extra=_DOMAIN,
        )
        return equity_curve

    if is_bar_count >= len(equity_curve):
        logger.warning(
            "is_bar_count=%d >= len(equity_curve)=%d for '%s' — using full equity curve as OOS fallback",
            is_bar_count,
            len(equity_curve),
            strategy_name,
            extra=_DOMAIN,
        )
        return equity_curve

    return equity_curve[is_bar_count:]


# ─── Public API ──────────────────────────────────────────────────────────────

# DDL for equity_curves table
_EQUITY_CURVES_DDL: str = """
CREATE TABLE IF NOT EXISTS equity_curves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    date TEXT NOT NULL,
    portfolio_value REAL NOT NULL,
    UNIQUE(strategy_name, date)
);
""".strip()

# DDL for correlation_results table
_CORRELATION_RESULTS_DDL: str = """
CREATE TABLE IF NOT EXISTS correlation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    strategy_name TEXT NOT NULL,
    compared_to TEXT NOT NULL,
    comparison_type TEXT NOT NULL CHECK(comparison_type IN ('benchmark', 'strategy')),
    correlation REAL NOT NULL CHECK(correlation >= -1.0 AND correlation <= 1.0),
    correlation_mode TEXT NOT NULL CHECK(correlation_mode IN ('oos', 'full')),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    timestamp TEXT NOT NULL,
    UNIQUE(strategy_name, compared_to, period_start, period_end, correlation_mode)
);
""".strip()


class CorrelationAnalyzer:
    """Standalone correlation orchestrator for benchmark profiling and strategy redundancy detection.

    Constructor injection for all external dependencies.  ``VectorbtAdapter``
    instantiated ONCE at construction.  SQLite connections opened/closed
    per-operation (context manager pattern).
    """

    # ── Valid strategy statuses for compare_statuses validation ────────────
    _VALID_COMPARE_STATUSES: frozenset[str] = frozenset(
        {
            "screened",
            "evaluated",
            "agent_review",
            "discarded",
            "abandoned",
        }
    )

    _DEFAULT_BENCHMARKS: ClassVar[list[BenchmarkSymbolConfig]] = [
        BenchmarkSymbolConfig(name="S&P 500", symbol="SPY", sec_type="STK"),
        BenchmarkSymbolConfig(name="NASDAQ-100", symbol="QQQ", sec_type="STK"),
        BenchmarkSymbolConfig(name="Russell 2000", symbol="IWM", sec_type="STK"),
        BenchmarkSymbolConfig(name="US Bonds", symbol="AGG", sec_type="STK"),
        BenchmarkSymbolConfig(name="Gold", symbol="GLD", sec_type="STK"),
    ]

    _MIN_OVERLAP_OBSERVATIONS: int = 20

    def __init__(
        self,
        system_config: SystemConfig,
        parquet_store: object,
        registry_db_path: Path,
        project_root: Path | None = None,
    ) -> None:
        """Initialize with all dependencies via constructor injection.

        Parameters
        ----------
        system_config : SystemConfig
            Full system configuration (provides BacktestConfig for
            commission/slippage and CorrelationConfig for thresholds).
        parquet_store : ParquetStore
            Data access layer for OHLCV Parquet files.
        registry_db_path : Path
            Absolute path to strategy_registry.sqlite.
        project_root : Path | None
            Project root for strategy file discovery.  Defaults to CWD.

        Raises
        ------
        CorrelationError
            If registry DB path does not exist or is not a file.
        """
        # ── Step 1: Store immutable config + resolve paths ────────────────
        if not registry_db_path.exists():
            raise CorrelationError(
                f"Registry database not found at '{registry_db_path}'. "
                f"Run a parameter sweep first to create the strategy registry."
            )
        if not registry_db_path.is_file():
            raise CorrelationError(f"Registry database path is not a file: '{registry_db_path}'")

        self._system_config = system_config
        self._parquet_store = parquet_store
        self._registry_db_path = registry_db_path
        self._project_root: Path = (project_root or Path.cwd()).resolve()

        # ── Step 2: Extract correlation config ────────────────────────────
        corr_config = system_config.correlation

        # ── Step 3: Resolve benchmarks ────────────────────────────────────
        self._benchmarks: list[BenchmarkSymbolConfig] = (
            list(corr_config.benchmark_symbols) if corr_config.benchmark_symbols else list(self._DEFAULT_BENCHMARKS)
        )

        # ── Step 4: Resolve thresholds ────────────────────────────────────
        self._redundancy_floor: float = corr_config.thresholds.redundancy_floor
        self._diversification_ceiling: float = corr_config.thresholds.diversification_ceiling
        self._max_comparisons: int = corr_config.max_comparisons

        # ── Step 5: Resolve mode ──────────────────────────────────────────
        self._mode: str = corr_config.mode
        self._classification_basis: str = corr_config.classification_basis

        # ── Step 6: Instantiate VectorbtAdapter (same 4-param pattern) ────
        from src.backtest.vectorbt_screener import VectorbtAdapter

        backtest_cfg = system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get("equities", None)
        self._adapter = VectorbtAdapter(
            slippage_bps=float(backtest_cfg.default_slippage_bps),
            commission_rate=cost_cfg.rate if cost_cfg else 0.005,
            commission_minimum=cost_cfg.minimum if cost_cfg else 1.0,
            commission_maximum_pct=cost_cfg.maximum_pct if cost_cfg else 0.5,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )

        # ── Step 7: Resolve strategy_dir ──────────────────────────────────
        self._strategy_dir: Path = self._project_root / "src" / "strategy" / "implementations"

        # ── Step 8: Ensure DDL ────────────────────────────────────────────
        self._ensure_schema()

        logger.info(
            "CorrelationAnalyzer initialized (registry=%s, benchmarks=%d, mode=%s, basis=%s)",
            registry_db_path,
            len(self._benchmarks),
            self._mode,
            self._classification_basis,
            extra=_DOMAIN,
        )

    # ── DDL ───────────────────────────────────────────────────────────────

    def _ensure_schema(self) -> None:
        """Create equity_curves and correlation_results tables if they don't exist."""
        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute(_EQUITY_CURVES_DDL)
            conn.execute(_CORRELATION_RESULTS_DDL)
            conn.commit()
        finally:
            conn.close()
        logger.debug("Correlation schema ensured at %s", self._registry_db_path, extra=_DOMAIN)

    # ── Data Loading ─────────────────────────────────────────────────────

    def _load_benchmark_data(
        self,
        benchmark: BenchmarkSymbolConfig,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Load benchmark close prices from ParquetStore, filtered to date range.

        Returns
        -------
        tuple[np.ndarray, np.ndarray] | None
            ``(close_prices, dates)`` as 1-D float64 and date arrays, or
            ``None`` with WARNING log when no data available.
        """
        df: pd.DataFrame | None = self._parquet_store.read(  # type: ignore[attr-defined]
            benchmark.symbol,
            benchmark.sec_type,
            "1 day",
        )
        if df is None or df.empty:
            logger.warning(
                "No benchmark data for %s (%s) in ParquetStore",
                benchmark.name,
                benchmark.symbol,
                extra=_DOMAIN,
            )
            return None

        # Filter to date range
        if hasattr(df.index, "tz") and df.index.tz is not None:
            start_ts = pd.Timestamp(period_start, tz="UTC")
            end_ts = pd.Timestamp(period_end, tz="UTC")
        else:
            start_ts = pd.Timestamp(period_start.replace(tzinfo=None))
            end_ts = pd.Timestamp(period_end.replace(tzinfo=None))

        mask = (df.index >= start_ts) & (df.index <= end_ts)
        filtered = df.loc[mask]

        if filtered.empty:
            logger.warning(
                "No benchmark data for %s (%s) in range %s to %s",
                benchmark.name,
                benchmark.symbol,
                period_start.strftime("%Y-%m-%d"),
                period_end.strftime("%Y-%m-%d"),
                extra=_DOMAIN,
            )
            return None

        close_prices = filtered["close"].to_numpy(dtype=np.float64)
        dates = filtered.index.date if hasattr(filtered.index, "date") else filtered.index.to_numpy()
        dates = np.array(dates)

        return (close_prices, dates)

    def _derive_trading_days(
        self,
        equity_curve: NDArray[np.float64],
        period_start: datetime,
        period_end: datetime,
        benchmark_dates: NDArray[np.float64] | None = None,
    ) -> NDArray[np.float64]:
        """Generate daily date index aligned to the benchmark trading calendar.

        If ``benchmark_dates`` is provided, uses its date range. Otherwise
        generates a business-day range from period bounds.
        """
        if benchmark_dates is not None and len(benchmark_dates) > 0:
            return benchmark_dates[: len(equity_curve)]

        # Fallback: generate business-day range
        date_range = pd.bdate_range(
            start=period_start.strftime("%Y-%m-%d"),
            end=period_end.strftime("%Y-%m-%d"),
        )
        dates = np.array([d.date() for d in date_range])
        return dates[: len(equity_curve)]

    # ── Comparison Backtest Execution ─────────────────────────────────────

    def _load_or_backtest_equity_curve(
        self,
        strategy_name: str,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64], int | None, float | None] | None:
        """Load cached equity curve or run comparison backtest.

        Returns
        -------
        tuple[np.ndarray, np.ndarray, int | None, float | None] | None
            ``(equity_values, dates, is_bar_count, oos_sharpe)`` or ``None``
            on failure.  ``is_bar_count`` is from the ``strategies`` table.
        """
        start_str = period_start.strftime("%Y-%m-%d")
        end_str = period_end.strftime("%Y-%m-%d")

        # Load strategy metadata from registry
        conn = sqlite3.connect(str(self._registry_db_path))
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT optimized_parameters, metrics_json, is_bar_count FROM strategies WHERE strategy_name = ?",
                (strategy_name,),
            )
            row = cursor.fetchone()
        finally:
            conn.close()

        if row is None:
            logger.error(
                "Strategy '%s' not found in registry",
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        is_bar_count: int | None = row["is_bar_count"]
        oos_sharpe = self._extract_oos_sharpe(row["metrics_json"])

        # Check cached equity curve
        cached = self._load_cached_equity_curve(strategy_name, start_str, end_str, period_start, period_end)
        if cached is not None:
            return (*cached, is_bar_count, oos_sharpe)

        # Run comparison backtest
        backtest_result = self._run_comparison_backtest(strategy_name, period_start, period_end, row)
        if backtest_result is None:
            return None

        eq_values, eq_dates = backtest_result

        # Persist the newly computed equity curve (skip on failure per EC-11)
        self._persist_equity_curve(strategy_name, eq_dates, eq_values)

        return (eq_values, eq_dates, is_bar_count, oos_sharpe)

    def _load_cached_equity_curve(
        self,
        strategy_name: str,
        start_str: str,
        end_str: str,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Load cached equity curve if coverage >= 90%.

        Returns ``(values, dates)`` or ``None`` if insufficient coverage.
        """
        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT date, portfolio_value FROM equity_curves "
                "WHERE strategy_name = ? AND date >= ? AND date <= ? "
                "ORDER BY date",
                (strategy_name, start_str, end_str),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()

        if not rows:
            return None

        # Compute trading days in range for coverage check
        trading_days = pd.bdate_range(
            start=period_start.strftime("%Y-%m-%d"),
            end=period_end.strftime("%Y-%m-%d"),
        )
        total_trading_days = len(trading_days)
        if total_trading_days == 0:
            return None

        coverage = len(rows) / total_trading_days
        min_coverage = 0.90

        if coverage < min_coverage:
            logger.info(
                "Cached equity curve for '%s' has %.1f%% coverage (need %.0f%%) — re-running backtest",
                strategy_name,
                coverage * 100,
                min_coverage * 100,
                extra=_DOMAIN,
            )
            return None

        dates = np.array(
            [
                datetime.strptime(r[0], "%Y-%m-%d").replace(tzinfo=UTC).date() if isinstance(r[0], str) else r[0]
                for r in rows
            ]
        )
        values = np.array([r[1] for r in rows], dtype=np.float64)
        return (values, dates)

    def _run_comparison_backtest(
        self,
        strategy_name: str,
        period_start: datetime,
        period_end: datetime,
        registry_row: sqlite3.Row,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Run a single-pass VectorbtAdapter backtest for a comparison strategy.

        Returns ``(daily_equity_curve, dates)`` or ``None`` on failure.
        """
        # ── Parse optimized_parameters ────────────────────────────────────
        parameters = self._parse_strategy_params(strategy_name, registry_row)
        if parameters is None:
            return None

        # ── Resolve strategy class and parameter_space ────────────────────
        resolved = self._resolve_strategy_class(strategy_name)
        if resolved is None:
            return None
        strategy_class, parameter_space = resolved

        # ── Load price data and run backtest ──────────────────────────────
        return self._execute_comparison_simulation(
            strategy_name,
            strategy_class,
            parameter_space,
            parameters,
            period_start,
            period_end,
        )

    def _parse_strategy_params(
        self,
        strategy_name: str,
        registry_row: sqlite3.Row,
    ) -> dict[str, float] | None:
        """Parse optimized_parameters JSON from a registry row."""
        raw_params = registry_row["optimized_parameters"]
        if raw_params is None:
            logger.error(
                "Strategy '%s' has NULL optimized_parameters — skipping comparison",
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        try:
            return json.loads(raw_params)  # type: ignore[no-any-return]
        except (json.JSONDecodeError, TypeError) as exc:
            logger.error(
                "Strategy '%s' has invalid optimized_parameters JSON: %s",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )
            return None

    def _resolve_strategy_class(
        self,
        strategy_name: str,
    ) -> tuple[type, object] | None:
        """Resolve strategy name to class + parameter_space.

        Returns ``(strategy_class, parameter_space)`` or ``None``.
        """
        strategy_class = self._import_strategy_class(strategy_name)
        if strategy_class is None:
            return None

        parameter_space = self._extract_parameter_space(strategy_name, strategy_class)
        if parameter_space is None:
            return None

        return (strategy_class, parameter_space)

    def _import_strategy_class(self, strategy_name: str) -> type | None:
        """Import a strategy module and return the first BaseStrategy subclass."""
        from src.strategy.validation_gate import load_strategy_class

        strategy_path = self._strategy_dir / f"{strategy_name}.py"
        try:
            return load_strategy_class(strategy_path)
        except (FileNotFoundError, ImportError, TypeError) as exc:
            logger.error("Failed to load strategy '%s': %s — skipping comparison", strategy_name, exc, extra=_DOMAIN)
            return None

    def _extract_parameter_space(self, strategy_name: str, strategy_class: type) -> object | None:
        """Extract and validate parameter_space from a strategy class."""
        from src.backtest.parameter_sweep import ParameterSpace

        raw_space = getattr(strategy_class, "parameter_space", None)
        if raw_space is None:
            logger.error(
                "Strategy class '%s' has no 'parameter_space' attribute (EC-9)",
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        if isinstance(raw_space, ParameterSpace):
            return raw_space

        if isinstance(raw_space, dict):
            try:
                return ParameterSpace.model_validate(raw_space)
            except Exception as exc:
                logger.error(
                    "Strategy '%s' parameter_space validation failed: %s",
                    strategy_name,
                    exc,
                    extra=_DOMAIN,
                )
                return None

        logger.error(
            "Strategy '%s' parameter_space must be ParameterSpace or dict, got %s",
            strategy_name,
            type(raw_space).__name__,
            extra=_DOMAIN,
        )
        return None

    def _execute_comparison_simulation(
        self,
        strategy_name: str,
        strategy_class: type,
        parameter_space: object,
        parameters: dict[str, float],
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Load price data, run VectorbtAdapter, downsample to daily."""
        # Instantiate strategy to get bar_size and symbol
        try:
            instance = strategy_class(parameters)
            bar_size: str = instance.timeframe
            symbols_attr = getattr(instance, "symbols", None)
            if symbols_attr and isinstance(symbols_attr, list) and len(symbols_attr) > 0:
                symbol: str = symbols_attr[0]
            else:
                symbol = getattr(instance, "symbol", None)  # type: ignore[assignment]
        except Exception as exc:
            logger.error("Failed to instantiate strategy '%s': %s", strategy_name, exc, extra=_DOMAIN)
            return None

        # Fallback: discover available symbols from ParquetStore for this bar_size.
        # Strategies don't carry a symbol attribute — the symbol comes from the
        # CLI/sweep context.  When unavailable, use the first symbol that has
        # data at the required bar_size.
        if symbol is None:
            available = self._parquet_store.list_symbols("STK", bar_size)  # type: ignore[attr-defined]
            if available:
                symbol = available[0]
                logger.info(
                    "Strategy '%s' has no symbol attribute — using '%s' from ParquetStore",
                    strategy_name,
                    symbol,
                    extra=_DOMAIN,
                )
            else:
                logger.error(
                    "Strategy '%s' has no symbol attribute and no STK data found for bar_size '%s'",
                    strategy_name,
                    bar_size,
                    extra=_DOMAIN,
                )
                return None

        # Load price data
        price_data = self._load_price_data_for_backtest(strategy_name, symbol, bar_size, period_start, period_end)
        if price_data is None:
            return None

        # Run simulation
        return self._run_vectorbt_and_downsample(
            strategy_name,
            price_data,
            parameters,
            parameter_space,
            bar_size,
            period_start,
            period_end,
        )

    def _load_price_data_for_backtest(
        self,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        period_start: datetime,
        period_end: datetime,
    ) -> dict[str, NDArray[np.float64]] | None:
        """Load and filter OHLCV data for a comparison backtest."""
        df: pd.DataFrame | None = self._parquet_store.read(symbol, "STK", bar_size)  # type: ignore[attr-defined]
        if df is None or df.empty:
            logger.error(
                "No ParquetStore data for STK/%s/%s — skipping comparison for '%s'",
                symbol,
                bar_size,
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        if hasattr(df.index, "tz") and df.index.tz is not None:
            start_ts = pd.Timestamp(period_start) if period_start.tzinfo else pd.Timestamp(period_start, tz="UTC")
            end_ts = pd.Timestamp(period_end) if period_end.tzinfo else pd.Timestamp(period_end, tz="UTC")
        else:
            start_ts = pd.Timestamp(period_start.replace(tzinfo=None))
            end_ts = pd.Timestamp(period_end.replace(tzinfo=None))

        filtered = df.loc[(df.index >= start_ts) & (df.index <= end_ts)]
        if filtered.empty:
            logger.error(
                "No data in date range for %s/%s — skipping comparison for '%s'",
                symbol,
                bar_size,
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        return {
            "open": filtered["open"].to_numpy(dtype=np.float64),
            "high": filtered["high"].to_numpy(dtype=np.float64),
            "low": filtered["low"].to_numpy(dtype=np.float64),
            "close": filtered["close"].to_numpy(dtype=np.float64),
            "volume": filtered["volume"].to_numpy(dtype=np.float64),
        }

    def _run_vectorbt_and_downsample(
        self,
        strategy_name: str,
        price_data: dict[str, NDArray[np.float64]],
        parameters: dict[str, float],
        parameter_space: object,
        bar_size: str,
        period_start: datetime,
        period_end: datetime,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64]] | None:
        """Run VectorbtAdapter simulation and downsample result to daily."""
        param_grid = [parameters]

        try:
            equity_curves_2d, _, _ = self._adapter.execute_vectorized(
                price_data=price_data,
                param_grid=param_grid,
                indicators=parameter_space.indicators,  # type: ignore[attr-defined]
                entry_rule=parameter_space.entry_rule,  # type: ignore[attr-defined]
                exit_rule=parameter_space.exit_rule,  # type: ignore[attr-defined]
                short_entry_rule=parameter_space.short_entry_rule,  # type: ignore[attr-defined]
                short_exit_rule=parameter_space.short_exit_rule,  # type: ignore[attr-defined]
            )
        except Exception as exc:
            logger.error("VectorbtAdapter failed for '%s': %s", strategy_name, exc, extra=_DOMAIN)
            return None

        if equity_curves_2d.shape[1] == 0 or equity_curves_2d.shape[0] < 2:  # noqa: PLR2004
            logger.error(
                "Backtest for '%s' produced insufficient equity curve (shape=%s)",
                strategy_name,
                equity_curves_2d.shape,
                extra=_DOMAIN,
            )
            return None

        raw_equity = equity_curves_2d[:, 0].astype(np.float64)
        daily_equity = _downsample_to_daily(raw_equity, bar_size)

        if len(daily_equity) < 2:  # noqa: PLR2004
            logger.error(
                "Downsampled equity curve for '%s' has fewer than 2 values",
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        trading_days = pd.bdate_range(
            start=period_start.strftime("%Y-%m-%d"),
            end=period_end.strftime("%Y-%m-%d"),
        )
        dates = np.array([d.date() for d in trading_days][: len(daily_equity)])

        return (daily_equity, dates)

    def _extract_oos_sharpe(self, metrics_json_str: str | None) -> float | None:
        """Extract OOS Sharpe from metrics_json using structured format.

        Reads ``metrics_data["oos_metrics"]["sharpe"]``. Feature 3.3b ensures
        structured format is the only format.  Returns ``None`` if missing,
        malformed, or non-finite.
        """
        if metrics_json_str is None:
            return None

        try:
            metrics_data = json.loads(metrics_json_str)
        except (json.JSONDecodeError, TypeError):
            return None

        oos_metrics = metrics_data.get("oos_metrics") if isinstance(metrics_data, dict) else None
        if not isinstance(oos_metrics, dict):
            return None

        sharpe = oos_metrics.get("sharpe")
        if sharpe is None:
            return None

        try:
            sharpe_val = float(sharpe)
            return sharpe_val if math.isfinite(sharpe_val) else None
        except (TypeError, ValueError):
            return None

    # ── Persistence ──────────────────────────────────────────────────────

    def _persist_equity_curve(
        self,
        strategy_name: str,
        dates: NDArray[np.float64],
        values: NDArray[np.float64],
    ) -> bool:
        """INSERT equity curve rows transactionally.

        On coverage miss, DELETE existing + INSERT new within a single
        transaction.  Returns ``True`` on success, ``False`` on SQLite error.
        Error handling asymmetry (EC-11): equity curve persistence errors
        skip and continue — they do NOT raise.
        """
        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            cursor = conn.cursor()

            # Delete existing rows for this strategy (full replacement)
            cursor.execute(
                "DELETE FROM equity_curves WHERE strategy_name = ?",
                (strategy_name,),
            )

            # Insert new rows
            rows_to_insert = [(strategy_name, str(dates[i]), float(values[i])) for i in range(len(dates))]
            cursor.executemany(
                "INSERT INTO equity_curves (strategy_name, date, portfolio_value) VALUES (?, ?, ?)",
                rows_to_insert,
            )

            conn.commit()
            logger.debug(
                "Persisted %d equity curve rows for '%s'",
                len(rows_to_insert),
                strategy_name,
                extra=_DOMAIN,
            )
            return True

        except sqlite3.Error as exc:
            conn.rollback()
            logger.error(
                "Failed to persist equity curve for '%s': %s",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )
            return False
        finally:
            conn.close()

    def _persist_correlation_results(
        self,
        strategy_name: str,
        entries: list[tuple[str, str, float, str, str, str]],
    ) -> None:
        """INSERT/UPSERT correlation_results rows transactionally.

        Each entry is ``(compared_to, comparison_type, correlation,
        correlation_mode, period_start, period_end)``.

        Error handling asymmetry (EC-11): correlation result persistence
        errors RAISE to the caller — they are NOT silently discarded.
        """
        timestamp_str = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        conn = sqlite3.connect(str(self._registry_db_path))
        try:
            conn.execute("PRAGMA busy_timeout=5000;")
            cursor = conn.cursor()

            for compared_to, comparison_type, corr, corr_mode, p_start, p_end in entries:
                cursor.execute(
                    "INSERT INTO correlation_results "
                    "(strategy_name, compared_to, comparison_type, correlation, "
                    "correlation_mode, period_start, period_end, timestamp) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(strategy_name, compared_to, period_start, period_end, correlation_mode) "
                    "DO UPDATE SET correlation = excluded.correlation, timestamp = excluded.timestamp",
                    (strategy_name, compared_to, comparison_type, corr, corr_mode, p_start, p_end, timestamp_str),
                )

            conn.commit()
            logger.debug(
                "Persisted %d correlation results for '%s'",
                len(entries),
                strategy_name,
                extra=_DOMAIN,
            )

        except sqlite3.Error as exc:
            conn.rollback()
            raise CorrelationError(f"Failed to persist correlation results for '{strategy_name}': {exc}") from exc
        finally:
            conn.close()

    # ── Public Methods ────────────────────────────────────────────────────

    def run_benchmark_correlation(
        self,
        equity_curve: NDArray[np.float64],
        period_start: datetime,
        period_end: datetime,
        strategy_name: str = "candidate",
        is_bar_count: int | None = None,
        mode: str | None = None,
    ) -> BenchmarkCorrelationResult:
        """Correlate equity curve log-returns against all configured benchmarks.

        Parameters
        ----------
        equity_curve : NDArray[np.float64]
            1-D float64, ≥2 values, all positive and finite.
        period_start, period_end : datetime
            Date range (UTC-aware).
        strategy_name : str
            For log messages and OOS slicing context.
        is_bar_count : int | None
            OOS split point from the strategies table.
        mode : str | None
            Override config mode for this call (``"oos"``/``"full"``/``"both"``).

        Raises
        ------
        CorrelationError
            If equity curve has fewer than 2 values.
        ValueError
            If any equity curve value is zero or negative.
        """
        # Validate equity curve
        if len(equity_curve) < 2:  # noqa: PLR2004
            raise CorrelationError(f"Equity curve must have at least 2 values, got {len(equity_curve)}")

        effective_mode = mode if mode is not None else self._mode
        start_str = period_start.strftime("%Y-%m-%d")
        end_str = period_end.strftime("%Y-%m-%d")

        oos_correlations: list[BenchmarkCorrelation] = []
        full_correlations: list[BenchmarkCorrelation] = []

        for benchmark in self._benchmarks:
            bench_data = self._load_benchmark_data(benchmark, period_start, period_end)

            if effective_mode in ("oos", "both"):
                oos_corr = self._compute_benchmark_entry(
                    benchmark,
                    equity_curve,
                    is_bar_count,
                    strategy_name,
                    bench_data,
                    period_start,
                    period_end,
                    "oos",
                )
                oos_correlations.append(oos_corr)

            if effective_mode in ("full", "both"):
                full_corr = self._compute_benchmark_entry(
                    benchmark,
                    equity_curve,
                    None,
                    strategy_name,
                    bench_data,
                    period_start,
                    period_end,
                    "full",
                )
                full_correlations.append(full_corr)

        # Return result based on mode — use OOS as primary when available
        primary = oos_correlations if oos_correlations else full_correlations
        return BenchmarkCorrelationResult(
            correlations=primary,
            period_start=start_str,
            period_end=end_str,
        )

    def _compute_benchmark_entry(
        self,
        benchmark: BenchmarkSymbolConfig,
        equity_curve: NDArray[np.float64],
        is_bar_count: int | None,
        strategy_name: str,
        bench_data: tuple[NDArray[np.float64], NDArray[np.float64]] | None,
        period_start: datetime,
        period_end: datetime,
        curve_mode: str,
    ) -> BenchmarkCorrelation:
        """Compute a single benchmark correlation entry for one mode."""
        if bench_data is None:
            return BenchmarkCorrelation(
                benchmark_name=benchmark.name,
                benchmark_symbol=benchmark.symbol,
                correlation=None,
                interpretation=f"No data available for {benchmark.symbol}",
            )

        bench_close, bench_dates = bench_data

        # Derive curve for this mode
        if curve_mode == "oos" and is_bar_count is not None:
            curve = _derive_oos_equity_curve(equity_curve, is_bar_count, strategy_name)
        else:
            curve = equity_curve

        if len(curve) < 2:  # noqa: PLR2004
            return BenchmarkCorrelation(
                benchmark_name=benchmark.name,
                benchmark_symbol=benchmark.symbol,
                correlation=None,
                interpretation=f"Insufficient equity curve data ({len(curve)} values)",
            )

        # Compute log-returns
        try:
            eq_returns = _compute_log_returns(curve)
        except ValueError as exc:
            raise ValueError(f"Equity curve validation failed: {exc}") from exc

        bench_returns = _compute_log_returns(bench_close)

        # Derive trading days for equity curve
        eq_dates = self._derive_trading_days(curve, period_start, period_end, bench_dates)
        # Trim to match returns length (N-1)
        eq_dates_trimmed = eq_dates[1 : len(eq_returns) + 1] if len(eq_dates) > len(eq_returns) else eq_dates
        bench_dates_trimmed = (
            bench_dates[1 : len(bench_returns) + 1] if len(bench_dates) > len(bench_returns) else bench_dates
        )

        r = _align_and_correlate(eq_returns, eq_dates_trimmed, bench_returns, bench_dates_trimmed)

        interpretation = _interpret_correlation(r, benchmark.name)
        return BenchmarkCorrelation(
            benchmark_name=benchmark.name,
            benchmark_symbol=benchmark.symbol,
            correlation=r,
            interpretation=interpretation,
        )

    def run_strategy_correlation(
        self,
        strategy_name: str,
        equity_curve: NDArray[np.float64],
        period_start: datetime,
        period_end: datetime,
        compare_statuses: list[str] | None = None,
        is_bar_count: int | None = None,
        mode: str | None = None,
        candidate_oos_sharpe: float | None = None,
    ) -> StrategyCorrelationResult:
        """Correlate against registered strategies. Runs comparison backtests if needed.

        Parameters
        ----------
        strategy_name : str
            Candidate strategy name (excluded from comparison set).
        equity_curve : NDArray[np.float64]
            Candidate's equity curve (1-D float64).
        compare_statuses : list[str] | None
            Status filter. Defaults to ``["evaluated", "agent_review"]``.
        is_bar_count : int | None
            Candidate's IS bar count for OOS slicing.
        mode : str | None
            Override config mode.
        candidate_oos_sharpe : float | None
            Candidate's OOS Sharpe for replacement analysis.

        Raises
        ------
        CorrelationError
            If any compare_statuses value is invalid.
        """
        effective_mode = mode if mode is not None else self._mode
        statuses = compare_statuses if compare_statuses is not None else ["evaluated", "agent_review"]

        # Validate statuses
        for s in statuses:
            if s not in self._VALID_COMPARE_STATUSES:
                raise CorrelationError(
                    f"Invalid compare_status '{s}'. Valid values: {sorted(self._VALID_COMPARE_STATUSES)}"
                )

        start_str = period_start.strftime("%Y-%m-%d")
        end_str = period_end.strftime("%Y-%m-%d")

        # Query matching strategies
        comparison_rows = self._query_comparison_strategies(statuses, strategy_name)

        oos_correlations: list[StrategyCorrelation] = []
        full_correlations: list[StrategyCorrelation] = []

        for row in comparison_rows:
            comp_name = row["strategy_name"]
            comp_status = row["status"]
            comp_is_bar_count: int | None = row["is_bar_count"]

            # Load or backtest comparison equity curve
            result = self._load_or_backtest_equity_curve(comp_name, period_start, period_end)
            if result is None:
                entry = StrategyCorrelation(
                    strategy_name=comp_name,
                    status=comp_status,
                    correlation=None,
                    is_redundant=False,
                    is_diversifying=False,
                    replacement_candidate=False,
                )
                if effective_mode in ("oos", "both"):
                    oos_correlations.append(entry)
                if effective_mode in ("full", "both"):
                    full_correlations.append(entry)
                continue

            comp_values, comp_dates, _, comp_oos_sharpe = result

            if effective_mode in ("oos", "both"):
                oos_entry = self._correlate_strategy_pair(
                    strategy_name,
                    equity_curve,
                    is_bar_count,
                    comp_name,
                    comp_status,
                    comp_values,
                    comp_dates,
                    comp_is_bar_count,
                    candidate_oos_sharpe,
                    comp_oos_sharpe,
                    period_start,
                    period_end,
                    "oos",
                )
                oos_correlations.append(oos_entry)

            if effective_mode in ("full", "both"):
                full_entry = self._correlate_strategy_pair(
                    strategy_name,
                    equity_curve,
                    None,
                    comp_name,
                    comp_status,
                    comp_values,
                    comp_dates,
                    None,
                    candidate_oos_sharpe,
                    comp_oos_sharpe,
                    period_start,
                    period_end,
                    "full",
                )
                full_correlations.append(full_entry)

        primary = oos_correlations if oos_correlations else full_correlations
        return StrategyCorrelationResult(
            correlations=primary,
            period_start=start_str,
            period_end=end_str,
        )

    def _query_comparison_strategies(
        self,
        statuses: list[str],
        exclude_name: str,
    ) -> list[sqlite3.Row]:
        """Query strategies table, exclude self, truncate to max_comparisons."""
        placeholders = ", ".join("?" for _ in statuses)
        query = (
            "SELECT strategy_name, status, is_bar_count, metrics_json "
            "FROM strategies WHERE status IN (" + placeholders + ") "
            "AND strategy_name != ? "
            "ORDER BY strategy_name ASC"
        )
        conn = sqlite3.connect(str(self._registry_db_path))
        conn.row_factory = sqlite3.Row
        try:
            cursor = conn.cursor()
            cursor.execute(query, (*statuses, exclude_name))
            rows = cursor.fetchall()
        finally:
            conn.close()

        if len(rows) > self._max_comparisons:
            logger.warning(
                "Truncating comparison set from %d to %d strategies (max_comparisons)",
                len(rows),
                self._max_comparisons,
                extra=_DOMAIN,
            )
            rows = rows[: self._max_comparisons]

        return rows

    def _correlate_strategy_pair(  # noqa: PLR0913
        self,
        candidate_name: str,
        candidate_curve: NDArray[np.float64],
        candidate_is_bar_count: int | None,
        comp_name: str,
        comp_status: str,
        comp_values: NDArray[np.float64],
        comp_dates: NDArray[np.float64],
        comp_is_bar_count: int | None,
        candidate_sharpe: float | None,
        comp_sharpe: float | None,
        period_start: datetime,
        period_end: datetime,
        curve_mode: str,
    ) -> StrategyCorrelation:
        """Compute correlation between candidate and one comparison strategy."""
        # Derive curves for this mode
        if curve_mode == "oos" and candidate_is_bar_count is not None:
            cand_curve = _derive_oos_equity_curve(candidate_curve, candidate_is_bar_count, candidate_name)
        else:
            cand_curve = candidate_curve

        if curve_mode == "oos" and comp_is_bar_count is not None:
            comp_curve = _derive_oos_equity_curve(comp_values, comp_is_bar_count, comp_name)
        else:
            comp_curve = comp_values

        none_entry = StrategyCorrelation(
            strategy_name=comp_name,
            status=comp_status,
            correlation=None,
            is_redundant=False,
            is_diversifying=False,
            replacement_candidate=False,
        )

        if len(cand_curve) < 2 or len(comp_curve) < 2:  # noqa: PLR2004
            return none_entry

        try:
            cand_returns = _compute_log_returns(cand_curve)
            comp_returns = _compute_log_returns(comp_curve)
        except ValueError:
            return none_entry

        cand_dates = self._derive_trading_days(cand_curve, period_start, period_end)
        cand_dates_trimmed = (
            cand_dates[1 : len(cand_returns) + 1] if len(cand_dates) > len(cand_returns) else cand_dates
        )
        comp_dates_trimmed = (
            comp_dates[1 : len(comp_returns) + 1] if len(comp_dates) > len(comp_returns) else comp_dates
        )

        r = _align_and_correlate(cand_returns, cand_dates_trimmed, comp_returns, comp_dates_trimmed)

        is_redundant, is_diversifying, replacement = _classify_correlation(
            r,
            candidate_sharpe,
            comp_sharpe,
            self._redundancy_floor,
            self._diversification_ceiling,
        )

        return StrategyCorrelation(
            strategy_name=comp_name,
            status=comp_status,
            correlation=r,
            is_redundant=is_redundant,
            is_diversifying=is_diversifying,
            replacement_candidate=replacement,
        )

    def run_full(
        self,
        strategy_name: str,
        equity_curve: NDArray[np.float64],
        period_start: datetime,
        period_end: datetime,
        compare_statuses: list[str] | None = None,
        is_bar_count: int | None = None,
        mode: str | None = None,
        candidate_oos_sharpe: float | None = None,
    ) -> FullCorrelationResult:
        """Benchmark + strategy correlation in one call. Persists results.

        Returns a ``FullCorrelationResult`` with dual-mode fields populated
        according to the effective mode.  Classification flags are derived
        exclusively from the ``classification_basis`` set.
        """
        effective_mode = mode if mode is not None else self._mode
        start_str = period_start.strftime("%Y-%m-%d")
        end_str = period_end.strftime("%Y-%m-%d")

        # ── Benchmark correlation ─────────────────────────────────────────
        oos_bench: list[BenchmarkCorrelation] = []
        full_bench: list[BenchmarkCorrelation] = []

        try:
            for benchmark in self._benchmarks:
                bench_data = self._load_benchmark_data(benchmark, period_start, period_end)

                if effective_mode in ("oos", "both"):
                    entry = self._compute_benchmark_entry(
                        benchmark,
                        equity_curve,
                        is_bar_count,
                        strategy_name,
                        bench_data,
                        period_start,
                        period_end,
                        "oos",
                    )
                    oos_bench.append(entry)

                if effective_mode in ("full", "both"):
                    entry = self._compute_benchmark_entry(
                        benchmark,
                        equity_curve,
                        None,
                        strategy_name,
                        bench_data,
                        period_start,
                        period_end,
                        "full",
                    )
                    full_bench.append(entry)
        except ValueError:
            logger.error("Benchmark correlation failed due to invalid equity curve", extra=_DOMAIN)
            raise

        # ── Strategy correlation ──────────────────────────────────────────
        oos_strat: list[StrategyCorrelation] = []
        full_strat: list[StrategyCorrelation] = []

        try:
            statuses = compare_statuses if compare_statuses is not None else ["evaluated", "agent_review"]
            comparison_rows = self._query_comparison_strategies(statuses, strategy_name)

            for row in comparison_rows:
                comp_name = row["strategy_name"]
                comp_status = row["status"]
                comp_is_bar_count: int | None = row["is_bar_count"]

                result = self._load_or_backtest_equity_curve(comp_name, period_start, period_end)
                if result is None:
                    none_entry = StrategyCorrelation(
                        strategy_name=comp_name,
                        status=comp_status,
                        correlation=None,
                        is_redundant=False,
                        is_diversifying=False,
                        replacement_candidate=False,
                    )
                    if effective_mode in ("oos", "both"):
                        oos_strat.append(none_entry)
                    if effective_mode in ("full", "both"):
                        full_strat.append(none_entry)
                    continue

                comp_values, comp_dates, _, comp_oos_sharpe = result

                if effective_mode in ("oos", "both"):
                    entry = self._correlate_strategy_pair(  # type: ignore[assignment]
                        strategy_name,
                        equity_curve,
                        is_bar_count,
                        comp_name,
                        comp_status,
                        comp_values,
                        comp_dates,
                        comp_is_bar_count,
                        candidate_oos_sharpe,
                        comp_oos_sharpe,
                        period_start,
                        period_end,
                        "oos",
                    )
                    oos_strat.append(entry)  # type: ignore[arg-type]

                if effective_mode in ("full", "both"):
                    entry = self._correlate_strategy_pair(  # type: ignore[assignment]
                        strategy_name,
                        equity_curve,
                        None,
                        comp_name,
                        comp_status,
                        comp_values,
                        comp_dates,
                        None,
                        candidate_oos_sharpe,
                        comp_oos_sharpe,
                        period_start,
                        period_end,
                        "full",
                    )
                    full_strat.append(entry)  # type: ignore[arg-type]

        except Exception as exc:
            logger.error(
                "Strategy correlation failed for '%s': %s — returning with empty strategy lists",
                strategy_name,
                exc,
                extra=_DOMAIN,
            )

        # ── Classification from basis set only ────────────────────────────
        basis_list = oos_strat if self._classification_basis == "oos" else full_strat

        highest = self._find_highest_correlation(basis_list)
        best_div = self._compute_best_diversifier(basis_list)
        replacements = [sc.strategy_name for sc in basis_list if sc.replacement_candidate]

        timestamp_str = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        full_result = FullCorrelationResult(
            oos_benchmark_correlations=oos_bench,
            full_benchmark_correlations=full_bench,
            oos_strategy_correlations=oos_strat,
            full_strategy_correlations=full_strat,
            highest_correlation=highest,
            best_diversifier=best_div,
            replacement_suggestions=replacements,
            classification_basis=self._classification_basis,
            mode=effective_mode,
            period_start=start_str,
            period_end=end_str,
            timestamp=timestamp_str,
        )

        # ── Persist results ───────────────────────────────────────────────
        self._persist_all_results(strategy_name, full_result, start_str, end_str)

        # ── Generate charts ───────────────────────────────────────────────
        self.generate_charts(full_result, strategy_name)

        return full_result

    @staticmethod
    def _find_highest_correlation(basis_list: list[StrategyCorrelation]) -> StrategyCorrelation | None:
        """Find the entry with largest abs(r) among non-None entries."""
        non_none = [sc for sc in basis_list if sc.correlation is not None]
        if not non_none:
            return None
        return max(non_none, key=lambda sc: abs(sc.correlation))  # type: ignore[arg-type]

    @staticmethod
    def _compute_best_diversifier(basis_list: list[StrategyCorrelation]) -> bool:
        """True if ≥1 non-None entry AND no abs(r) > 0.50."""
        _best_div_threshold = 0.50
        non_none = [sc for sc in basis_list if sc.correlation is not None]
        if not non_none:
            return False
        return all(abs(sc.correlation) <= _best_div_threshold for sc in non_none)  # type: ignore[arg-type]

    def _persist_all_results(
        self,
        strategy_name: str,
        result: FullCorrelationResult,
        start_str: str,
        end_str: str,
    ) -> None:
        """Persist benchmark and strategy correlation results."""
        entries: list[tuple[str, str, float, str, str, str]] = []

        for corr_list, corr_mode in [
            (result.oos_benchmark_correlations, "oos"),
            (result.full_benchmark_correlations, "full"),
        ]:
            entries.extend(
                (bc.benchmark_symbol, "benchmark", bc.correlation, corr_mode, start_str, end_str)
                for bc in corr_list
                if bc.correlation is not None
            )

        for corr_list_s, corr_mode_s in [
            (result.oos_strategy_correlations, "oos"),
            (result.full_strategy_correlations, "full"),
        ]:
            entries.extend(
                (sc.strategy_name, "strategy", sc.correlation, corr_mode_s, start_str, end_str)
                for sc in corr_list_s
                if sc.correlation is not None
            )

        if entries:
            self._persist_correlation_results(strategy_name, entries)

    def generate_charts(
        self,
        result: FullCorrelationResult,
        strategy_name: str,
    ) -> list[Path]:
        """Generate PNG charts. Returns list of created file paths. Empty on failure."""
        try:
            import plotly.graph_objects as go  # type: ignore[import-untyped]  # noqa: F401
            import plotly.io as pio  # type: ignore[import-untyped]  # noqa: F401
        except ImportError:
            logger.warning(
                "plotly/kaleido not available — skipping chart generation",
                extra=_DOMAIN,
            )
            return []

        output_dir = self._project_root / "research" / "correlation" / strategy_name
        output_dir.mkdir(parents=True, exist_ok=True)

        created: list[Path] = []

        # Benchmark bar charts
        for bench_list, mode_prefix in [
            (result.oos_benchmark_correlations, "oos"),
            (result.full_benchmark_correlations, "full"),
        ]:
            if not bench_list:
                continue
            path = self._generate_benchmark_chart(bench_list, output_dir, mode_prefix, result.mode)
            if path is not None:
                created.append(path)

        # Strategy heatmaps
        for strat_list, mode_prefix in [
            (result.oos_strategy_correlations, "oos"),
            (result.full_strategy_correlations, "full"),
        ]:
            if not strat_list:
                continue
            path = self._generate_heatmap(strategy_name, strat_list, output_dir, mode_prefix, result.mode)
            if path is not None:
                created.append(path)

        return created

    def _generate_benchmark_chart(
        self,
        correlations: list[BenchmarkCorrelation],
        output_dir: Path,
        mode_prefix: str,
        overall_mode: str,
    ) -> Path | None:
        """Horizontal bar chart of benchmark correlations."""
        import plotly.graph_objects as go
        import plotly.io as pio

        valid = [bc for bc in correlations if bc.correlation is not None]
        if not valid:
            return None

        names = [bc.benchmark_name for bc in valid]
        values = [bc.correlation for bc in valid]

        fig = go.Figure(go.Bar(x=values, y=names, orientation="h"))
        fig.update_layout(
            title=f"Benchmark Correlation ({mode_prefix})",
            xaxis_title="Pearson r",
            yaxis_title="Benchmark",
            xaxis={"range": [-1.0, 1.0]},
        )

        filename = f"{mode_prefix}_benchmark_correlation.png" if overall_mode == "both" else "benchmark_correlation.png"
        filepath = output_dir / filename

        try:
            pio.write_image(fig, str(filepath))
            logger.info("Generated benchmark chart: %s", filepath, extra=_DOMAIN)
            return filepath
        except Exception as exc:
            logger.warning("Failed to write benchmark chart %s: %s", filepath, exc, extra=_DOMAIN)
            return None

    def _generate_heatmap(
        self,
        strategy_name: str,
        correlations: list[StrategyCorrelation],
        output_dir: Path,
        mode_prefix: str,
        overall_mode: str,
    ) -> Path | None:
        """Pairwise correlation heatmap for ≥2 strategies with non-None correlation."""
        import plotly.graph_objects as go
        import plotly.io as pio

        valid = [sc for sc in correlations if sc.correlation is not None]
        min_for_heatmap = 2
        if len(valid) < min_for_heatmap:
            logger.info(
                "Fewer than %d valid correlations for heatmap — skipping",
                min_for_heatmap,
                extra=_DOMAIN,
            )
            return None

        labels = [strategy_name, *(sc.strategy_name for sc in valid)]
        n = len(labels)
        matrix = np.eye(n, dtype=np.float64)

        for i, sc in enumerate(valid):
            matrix[0, i + 1] = sc.correlation
            matrix[i + 1, 0] = sc.correlation

        fig = go.Figure(
            go.Heatmap(
                z=matrix.tolist(),
                x=labels,
                y=labels,
                zmin=-1.0,
                zmax=1.0,
                colorscale="RdBu_r",
            )
        )
        fig.update_layout(title=f"Strategy Correlation Heatmap ({mode_prefix})")

        filename = (
            f"{mode_prefix}_strategy_correlation_heatmap.png"
            if overall_mode == "both"
            else "strategy_correlation_heatmap.png"
        )
        filepath = output_dir / filename

        try:
            pio.write_image(fig, str(filepath))
            logger.info("Generated heatmap: %s", filepath, extra=_DOMAIN)
            return filepath
        except Exception as exc:
            logger.warning("Failed to write heatmap %s: %s", filepath, exc, extra=_DOMAIN)
            return None


__all__: list[str] = [
    "BenchmarkCorrelation",
    "BenchmarkCorrelationResult",
    "CorrelationAnalyzer",
    "FullCorrelationResult",
    "StrategyCorrelation",
    "StrategyCorrelationResult",
]
