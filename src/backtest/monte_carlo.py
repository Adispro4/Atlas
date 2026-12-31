"""Monte Carlo simulation for post-backtest probabilistic analysis.

Reshuffles trade sequences (or daily equity changes) from backtest results
across N iterations to produce probability distributions of outcomes
(confidence intervals, risk-of-ruin probabilities, drawdown distributions).

No imports from src/gateway/, src/execution/, src/dashboard/, or src/notifications/.

Feature 9.3 — RealTest-Inspired Research Enhancement.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

import numpy as np
from pydantic import BaseModel, Field, field_validator

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.metrics import METRIC_REGISTRY, TRADING_DAYS_PER_YEAR, MetricsCalculator
from src.core.const import BAR_SIZE_MINUTES, NAME_MAX_LENGTH, NAME_PATTERN, VALID_BAR_SIZES
from src.core.errors import MonteCarloError


if TYPE_CHECKING:
    from pathlib import Path

    from numpy.typing import NDArray


__all__: list[str] = [
    "DrawdownDistribution",
    "MonteCarloResult",
    "MonteCarloSimulator",
    "RuinProbability",
]

logger = logging.getLogger(__name__)

# ── Domain tag for structured logging ────────────────────────────────────────
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# ── Metric subsets per input mode ────────────────────────────────────────────
_MC_METRICS_TRADE: tuple[str, ...] = (
    "total_return",
    "max_drawdown",
    "sharpe",
    "sortino",
    "calmar",
    "win_rate",
    "profit_factor",
    "num_trades",
)
_MC_METRICS_DAILY: tuple[str, ...] = (
    "total_return",
    "max_drawdown",
    "sharpe",
    "sortino",
    "calmar",
)

# ── Simulation bounds ────────────────────────────────────────────────────────
_MAX_ITERATIONS: int = 1_000_000
_MIN_ITERATIONS: int = 10
_MIN_TRADES: int = 5
_MIN_DAILY_EQUITY: int = 6

# ── Memory management ────────────────────────────────────────────────────────
_CHUNK_MEMORY_LIMIT: int = 4_000_000_000  # 4 GB
_MAX_SAMPLED_CURVES: int = 10_000

# ── Input constraints ────────────────────────────────────────────────────────
_MAX_RUIN_THRESHOLDS: int = 100

# ── Validation bounds (avoids PLR2004 magic-value warnings) ───────────────────
_PERCENTILE_UPPER: float = 100.0
_RUIN_THRESHOLD_UPPER: float = 100.0
_PNL_CONSISTENCY_EPSILON: float = 1e-10
_ITERATION_WARNING_THRESHOLD: int = 50_000

# ── Defaults ─────────────────────────────────────────────────────────────────
_DEFAULT_PERCENTILES: list[float] = [5.0, 25.0, 50.0, 75.0, 95.0]
_DEFAULT_RUIN_THRESHOLDS: list[float] = [25.0, 50.0, 75.0]


# ═══════════════════════════════════════════════════════════════════════════════
# NaN-to-None validator helper
# ═══════════════════════════════════════════════════════════════════════════════


def _nan_to_none(v: object) -> object:
    """Convert NaN/Inf float values to ``None`` for Pydantic fields.

    Applied via ``@field_validator`` on model fields that may carry
    non-finite float values from NumPy computations.  Ensures JSON
    serialization safety (JSON has no NaN/Inf representation).
    """
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    return v


# ═══════════════════════════════════════════════════════════════════════════════
# Pydantic result models
# ═══════════════════════════════════════════════════════════════════════════════


class RuinProbability(BaseModel):
    """Single risk-of-ruin threshold result.

    Records the probability that, during any single iteration, the
    reconstructed equity drops by at least ``threshold_pct`` percent
    below its running peak (high-water mark).
    """

    model_config = {"frozen": True}

    threshold_pct: float = Field(gt=0.0, le=100.0)
    probability: float = Field(ge=0.0, le=1.0)


class DrawdownDistribution(BaseModel):
    """Drawdown distribution statistics across all iterations.

    Each field summarizes the per-iteration maximum drawdown values.
    Non-finite floats (NaN, ±Inf) are coerced to ``None`` via the
    ``_coerce_nan`` validator before type validation.
    """

    model_config = {"frozen": True}

    mean: float | None = None
    std: float | None = None
    median: float | None = None
    iqr_low: float | None = None  # 25th percentile
    iqr_high: float | None = None  # 75th percentile
    min_dd: float | None = None  # smallest per-iteration max drawdown
    max_dd: float | None = None  # largest per-iteration max drawdown

    @field_validator(
        "mean",
        "std",
        "median",
        "iqr_low",
        "iqr_high",
        "min_dd",
        "max_dd",
        mode="before",
    )
    @classmethod
    def _coerce_nan(cls, v: object) -> object:
        """Convert NaN/Inf to None before type validation."""
        return _nan_to_none(v)


class MonteCarloResult(BaseModel):
    """Root result model for a Monte Carlo simulation run.

    Contains the full output of a single ``MonteCarloSimulator.run()``
    invocation: percentile-based confidence intervals, risk-of-ruin
    probabilities, drawdown distribution, original baseline metrics,
    and summary statistics across all iterations.

    Does NOT use ``strict=True`` because JSON round-tripping requires
    float-key coercion in ``percentile_results`` (Req 15 AC 4).
    """

    model_config = {"frozen": True}

    run_id: str
    strategy_name: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z][a-z0-9_]*$",
    )
    method: Literal["bootstrap", "permutation", "block_bootstrap", "parametric"]
    equity_mode: Literal["additive", "multiplicative"]
    input_mode: Literal["trades", "daily_equity"]
    n_iterations: int = Field(ge=10)
    n_trades: int = Field(ge=5)
    initial_capital: float = Field(gt=0)
    percentiles_config: list[float]
    ruin_thresholds_config: list[float]
    percentile_results: dict[str, dict[float, float | None]]
    ruin_probabilities: list[RuinProbability]
    drawdown_distribution: DrawdownDistribution
    original_metrics: dict[str, float | None]
    summary_stats: dict[str, dict[str, float | None]]
    chart_paths: list[str] = Field(default_factory=list)
    report_path: str | None = None
    persisted: bool = False
    duration_seconds: float = Field(ge=0.0)
    created_at: str

    @field_validator("percentile_results", mode="before")
    @classmethod
    def _coerce_percentile_results(cls, v: object) -> object:
        """Coerce string float keys from JSON back to float, NaN values to None.

        When ``MonteCarloResult`` is serialized to JSON, the ``float`` dict
        keys in ``percentile_results`` become JSON string keys (e.g.
        ``"5.0"``).  On deserialization the raw data still has string keys,
        so this validator converts them back to ``float`` and applies
        ``_nan_to_none`` on every value.
        """
        if not isinstance(v, dict):
            return v
        result: dict[str, dict[float, float | None]] = {}
        for metric_name, pct_dict in v.items():
            if isinstance(pct_dict, dict):
                result[str(metric_name)] = {float(k): _nan_to_none(val) for k, val in pct_dict.items()}
            else:
                result[str(metric_name)] = pct_dict  # type: ignore[assignment]
        return result

    @field_validator("original_metrics", "summary_stats", mode="before")
    @classmethod
    def _coerce_nested_nan(cls, v: object) -> object:
        """Convert NaN/Inf to None in nested dict values.

        Handles both flat dicts (``original_metrics``: ``dict[str, float]``)
        and nested dicts (``summary_stats``: ``dict[str, dict[str, float]]``).
        """
        if not isinstance(v, dict):
            return v
        result: dict[str, object] = {}
        for key, val in v.items():
            if isinstance(val, dict):
                result[str(key)] = {str(k2): _nan_to_none(v2) for k2, v2 in val.items()}
            else:
                result[str(key)] = _nan_to_none(val)
        return result


# ═══════════════════════════════════════════════════════════════════════════════
# MonteCarloSimulator — core simulation engine
# ═══════════════════════════════════════════════════════════════════════════════

_VALID_METHODS: frozenset[str] = frozenset({"bootstrap", "permutation", "block_bootstrap", "parametric"})
_VALID_EQUITY_MODES: frozenset[str] = frozenset({"additive", "multiplicative"})
_VALID_DISTRIBUTIONS: frozenset[str] = frozenset({"normal", "student_t"})
_VALID_SAMPLE_METHODS: frozenset[str] = frozenset({"stride", "reservoir"})

# ── Metric display categories (for report formatting) ────────────────────────
_RATIO_METRICS: frozenset[str] = frozenset({"sharpe", "sortino", "calmar", "profit_factor"})
_PCT_METRICS: frozenset[str] = frozenset({"total_return", "max_drawdown", "win_rate"})
_COUNT_METRICS: frozenset[str] = frozenset({"num_trades"})


def _format_metric(name: str, v: float | None) -> str:
    """Format a metric value for Markdown report display."""
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "N/A"
    if name in _RATIO_METRICS:
        return f"{v:.4f}"
    if name in _PCT_METRICS:
        return f"{v * 100:.2f}%"
    if name in _COUNT_METRICS:
        return str(int(v))
    return f"{v:.2f}"


def _fmt_pct(v: float | None) -> str:
    """Format a drawdown percentage value (already in 0-100 scale)."""
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "N/A"
    return f"{v:.2f}%"


class MonteCarloSimulator:
    """Orchestrates Monte Carlo simulation on trade data or daily equity series.

    Accepts raw NumPy arrays.  Has no knowledge of strategy registries,
    ParquetStore, or VectorbtAdapter.  Chart and persistence are optional
    side effects controlled by constructor-injected paths (wired in Layer 3).

    Parameters
    ----------
    registry_db_path : Path | None
        Path to strategy_registry.sqlite for result persistence.
        None → skip persistence, set ``persisted=False``.
    output_dir : Path | None
        Directory for chart files and Markdown report.
        None → skip chart and report generation.
    """

    def __init__(
        self,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> None:
        self._registry_db_path = registry_db_path
        self._output_dir = output_dir

    # ── Input validation ──────────────────────────────────────────────────

    def _validate_inputs(  # noqa: PLR0912, PLR0913
        self,
        trade_pnls: NDArray[np.float64] | None,
        trade_records: NDArray[np.float64] | None,
        daily_equity: NDArray[np.float64] | None,
        equity_mode: str,
        n_iterations: int,
        initial_capital: float,
        percentiles: list[float],
        ruin_thresholds_pct: list[float],
        block_size: int,
    ) -> tuple[NDArray[np.float64], str, NDArray[np.float64] | None]:
        """Validate all inputs and determine the data pool and input mode.

        Returns
        -------
        tuple[NDArray, str, NDArray | None]
            ``(data_pool, input_mode, return_pcts)`` where *data_pool* is the
            1-D array to reshuffle, *input_mode* is ``"trades"`` or
            ``"daily_equity"``, and *return_pcts* is the return-percentage
            array for multiplicative mode (``None`` for additive).
        """
        # ── Parameter bounds ──────────────────────────────────────────────
        if equity_mode not in _VALID_EQUITY_MODES:
            msg = f"Invalid equity_mode {equity_mode!r}. Must be one of {sorted(_VALID_EQUITY_MODES)}"
            raise ValueError(msg)

        if not (_MIN_ITERATIONS <= n_iterations <= _MAX_ITERATIONS):
            msg = f"n_iterations must be in [{_MIN_ITERATIONS}, {_MAX_ITERATIONS}], got {n_iterations}"
            raise ValueError(msg)

        if not (math.isfinite(initial_capital) and initial_capital > 0):
            msg = f"initial_capital must be positive and finite, got {initial_capital}"
            raise ValueError(msg)

        if not percentiles:
            msg = "percentiles must be a non-empty list"
            raise ValueError(msg)
        for p in percentiles:
            if not (0.0 < p < _PERCENTILE_UPPER):
                msg = f"Each percentile must be in (0, 100) exclusive, got {p}"
                raise ValueError(msg)

        if len(ruin_thresholds_pct) > _MAX_RUIN_THRESHOLDS:
            msg = f"At most {_MAX_RUIN_THRESHOLDS} ruin thresholds allowed, got {len(ruin_thresholds_pct)}"
            raise ValueError(msg)
        for t in ruin_thresholds_pct:
            if not (0.0 < t <= _RUIN_THRESHOLD_UPPER):
                msg = f"Each ruin threshold must be in (0, 100], got {t}"
                raise ValueError(msg)

        if block_size < 2:  # noqa: PLR2004
            msg = f"block_size must be >= 2, got {block_size}"
            raise ValueError(msg)

        # ── Input mode priority ───────────────────────────────────────────
        has_trade_data = trade_pnls is not None or trade_records is not None

        if has_trade_data and daily_equity is not None:
            logger.warning(
                "Both trade data and daily_equity provided; using trade mode (daily_equity ignored)",
                extra=_DOMAIN,
            )

        if has_trade_data:
            return self._validate_trade_inputs(
                trade_pnls,
                trade_records,
                equity_mode,
                block_size,
            )

        if daily_equity is not None:
            return self._validate_daily_equity_inputs(
                daily_equity,
                equity_mode,
            )

        msg = "At least one of trade_pnls, trade_records, or daily_equity must be provided"
        raise ValueError(msg)

    def _validate_trade_inputs(  # noqa: PLR0912
        self,
        trade_pnls: NDArray[np.float64] | None,
        trade_records: NDArray[np.float64] | None,
        equity_mode: str,
        block_size: int,
    ) -> tuple[NDArray[np.float64], str, NDArray[np.float64] | None]:
        """Validate trade-mode inputs and return ``(data_pool, "trades", return_pcts)``."""
        effective_pnls: NDArray[np.float64]

        # Extract / reconcile PnLs
        if trade_records is not None:
            if trade_records.dtype != TRADE_RECORD_DTYPE:
                msg = f"trade_records dtype mismatch: expected {TRADE_RECORD_DTYPE}, got {trade_records.dtype}"
                raise TypeError(msg)
            record_pnls: NDArray[np.float64] = trade_records["pnl"].astype(np.float64)

            if trade_pnls is not None:
                if len(trade_pnls) != len(trade_records):
                    msg = (
                        f"Length mismatch: trade_pnls has {len(trade_pnls)} entries, "
                        f"trade_records has {len(trade_records)}"
                    )
                    raise ValueError(msg)
                max_diff = float(np.max(np.abs(trade_pnls - record_pnls)))
                if max_diff > _PNL_CONSISTENCY_EPSILON:
                    logger.warning(
                        "PnL mismatch between trade_pnls and trade_records['pnl'] "
                        "(max_diff=%.2e); using trade_records['pnl']",
                        max_diff,
                        extra=_DOMAIN,
                    )
                effective_pnls = record_pnls
            else:
                effective_pnls = record_pnls
        elif trade_pnls is not None:
            effective_pnls = np.asarray(trade_pnls, dtype=np.float64)
        else:
            msg = "At least one of trade_pnls or trade_records must be provided in trade mode"
            raise ValueError(msg)

        # Minimum trade count
        if len(effective_pnls) < _MIN_TRADES:
            msg = f"Minimum {_MIN_TRADES} trades required, got {len(effective_pnls)}"
            raise ValueError(msg)

        # Non-finite check
        n_bad = int(np.sum(~np.isfinite(effective_pnls)))
        if n_bad > 0:
            msg = f"trade_pnls contains {n_bad} non-finite value(s)"
            raise ValueError(msg)

        # Block size clamp
        if block_size > len(effective_pnls):
            logger.warning(
                "block_size=%d exceeds trade count=%d, clamping to %d",
                block_size,
                len(effective_pnls),
                len(effective_pnls),
                extra=_DOMAIN,
            )

        # Multiplicative prerequisites
        return_pcts: NDArray[np.float64] | None = None
        if equity_mode == "multiplicative":
            if trade_records is None:
                msg = "Multiplicative equity mode requires trade_records with return_pct field"
                raise ValueError(msg)
            rp = trade_records["return_pct"].astype(np.float64)
            n_bad_rp = int(np.sum(~np.isfinite(rp)))
            if n_bad_rp > 0:
                msg = f"return_pct contains {n_bad_rp} non-finite value(s)"
                raise ValueError(msg)
            if float(np.min(rp)) <= -1.0:
                msg = "return_pct contains value(s) <= -1.0, which is invalid for multiplicative mode"
                raise ValueError(msg)
            return_pcts = rp
            return rp, "trades", return_pcts

        return effective_pnls, "trades", return_pcts

    def _validate_daily_equity_inputs(
        self,
        daily_equity: NDArray[np.float64],
        equity_mode: str,
    ) -> tuple[NDArray[np.float64], str, NDArray[np.float64] | None]:
        """Validate daily-equity-mode inputs and return ``(data_pool, "daily_equity", return_pcts)``."""
        eq = np.asarray(daily_equity, dtype=np.float64)

        if len(eq) < _MIN_DAILY_EQUITY:
            msg = f"Minimum {_MIN_DAILY_EQUITY} daily equity values required, got {len(eq)}"
            raise ValueError(msg)

        n_bad = int(np.sum(~np.isfinite(eq)))
        if n_bad > 0:
            msg = f"daily_equity contains {n_bad} non-finite value(s)"
            raise ValueError(msg)

        if not (math.isfinite(float(eq[0])) and float(eq[0]) > 0):
            msg = f"daily_equity[0] must be positive and finite, got {float(eq[0])}"
            raise ValueError(msg)

        if equity_mode == "multiplicative":
            if float(np.min(eq)) <= 0:
                msg = "Multiplicative daily equity mode requires all positive equity values"
                raise ValueError(msg)
            pct_changes = np.diff(eq) / eq[:-1]
            if float(np.min(pct_changes)) <= -1.0:
                msg = "Daily equity percent changes contain value(s) <= -1.0"
                raise ValueError(msg)
            return pct_changes, "daily_equity", pct_changes

        # Additive: dollar changes
        dollar_changes = np.diff(eq)
        return dollar_changes, "daily_equity", None

    # ── Resampling methods ────────────────────────────────────────────────

    def _resample_permutation(
        self,
        data: NDArray[np.float64],
        rng: np.random.Generator,
    ) -> NDArray[np.float64]:
        """Uniform random permutation without replacement (Req 2)."""
        return rng.permutation(data)

    def _resample_bootstrap(
        self,
        data: NDArray[np.float64],
        rng: np.random.Generator,
    ) -> NDArray[np.float64]:
        """Sampling with replacement (Req 3)."""
        return rng.choice(data, size=len(data), replace=True)

    def _resample_block_bootstrap(
        self,
        data: NDArray[np.float64],
        rng: np.random.Generator,
        block_size: int,
    ) -> NDArray[np.float64]:
        """Circular block extraction with replacement (Req 4)."""
        n = len(data)
        effective_block = min(block_size, n)
        result_parts: list[NDArray[np.float64]] = []
        accumulated = 0
        while accumulated < n:
            start = int(rng.integers(0, n))
            needed = min(effective_block, n - accumulated)
            indices = np.arange(start, start + needed) % n
            result_parts.append(data[indices])
            accumulated += needed
        return np.concatenate(result_parts)

    def _resample_parametric(
        self,
        data: NDArray[np.float64],
        rng: np.random.Generator,
        distribution: str,
    ) -> NDArray[np.float64]:
        """Fit distribution, sample synthetic sequence (Req 5)."""
        n = len(data)
        if distribution == "normal":
            mu = float(np.mean(data))
            sigma = float(np.std(data, ddof=1))
            if sigma == 0.0:
                logger.warning(
                    "Zero variance in PnL data; parametric normal produces constant samples",
                    extra=_DOMAIN,
                )
                return np.full(n, mu, dtype=np.float64)
            return rng.normal(mu, sigma, size=n).astype(np.float64)

        # student_t — lazy import
        try:
            from scipy.stats import t as t_dist
        except ImportError as exc:
            raise ImportError(
                "scipy is required for parametric simulation with Student-t distribution. Install via: uv add scipy"
            ) from exc

        df, loc, scale = t_dist.fit(data)
        return t_dist.rvs(df, loc=loc, scale=scale, size=n, random_state=rng).astype(np.float64)

    # ── Equity reconstruction ─────────────────────────────────────────────

    def _reconstruct_equity(
        self,
        shuffled: NDArray[np.float64],
        initial_capital: float,
        equity_mode: str,
    ) -> NDArray[np.float64]:
        """Build cumulative equity curve from reshuffled data.

        Returns array of length ``len(shuffled) + 1`` (includes initial
        capital as the first element).
        """
        equity = np.empty(len(shuffled) + 1, dtype=np.float64)
        equity[0] = initial_capital
        if equity_mode == "additive":
            np.cumsum(shuffled, out=equity[1:])
            equity[1:] += initial_capital
        else:  # multiplicative
            np.cumprod(1.0 + shuffled, out=equity[1:])
            equity[1:] *= initial_capital
        return equity

    # ── Per-iteration metrics ─────────────────────────────────────────────

    def _compute_iteration_metrics(
        self,
        equity: NDArray[np.float64],
        pnls: NDArray[np.float64] | None,
        bars_per_year: float,
        input_mode: str,
    ) -> dict[str, float]:
        """Compute a subset of metrics for a single MC iteration.

        Uses direct ``METRIC_REGISTRY`` function calls — NOT
        ``MetricsCalculator.compute_all()`` — for performance (design
        decision D2).

        Sharpe, Sortino, and Calmar are computed directly via
        ``_annualize_metric()`` which already handles degenerate inputs
        (returns NaN).  Calling ``METRIC_REGISTRY`` first for these three
        is redundant since the result would be immediately overwritten.
        """
        metrics_to_compute = _MC_METRICS_TRADE if input_mode == "trades" else _MC_METRICS_DAILY
        results: dict[str, float] = {}
        for name in metrics_to_compute:
            if name in ("sharpe", "sortino", "calmar"):
                results[name] = self._annualize_metric(name, equity, bars_per_year)
            else:
                results[name] = METRIC_REGISTRY[name](equity, pnls)
        return results

    def _annualize_metric(  # noqa: PLR0911
        self,
        name: str,
        equity: NDArray[np.float64],
        bars_per_year: float,
    ) -> float:
        """Re-compute Sharpe/Sortino/Calmar with correct bar-size scaling."""
        if len(equity) < 2:  # noqa: PLR2004
            return float("nan")
        returns = np.diff(equity) / equity[:-1]
        mean_r = float(np.mean(returns))

        if name == "sharpe":
            std = float(np.std(returns, ddof=1)) if len(returns) >= 2 else float("nan")  # noqa: PLR2004
            if std == 0.0 or np.isnan(std):
                return float("nan")
            return mean_r / std * np.sqrt(bars_per_year)

        if name == "sortino":
            downside = returns[returns < 0]
            if len(downside) < 2:  # noqa: PLR2004
                return float("nan")
            ds_std = float(np.std(downside, ddof=1))
            if ds_std == 0.0 or np.isnan(ds_std):
                return float("nan")
            return mean_r / ds_std * np.sqrt(bars_per_year)

        if name == "calmar":
            peak = np.maximum.accumulate(equity)
            with np.errstate(divide="ignore", invalid="ignore"):
                dd_frac = np.where(peak > 0, (peak - equity) / peak, 0.0)
            max_dd_frac = float(np.max(dd_frac))
            if max_dd_frac == 0.0:
                return float("nan")
            total_ret = (equity[-1] - equity[0]) / equity[0]
            n_periods = len(equity) - 1
            ann_ret = total_ret * (bars_per_year / n_periods)
            return ann_ret / max_dd_frac

        return float("nan")

    def _compute_max_drawdown_from_peak(
        self,
        equity: NDArray[np.float64],
    ) -> float:
        """Maximum drawdown as a percentage (0-100+) from running peak.

        Uses single-pass ``np.maximum.accumulate`` for efficiency.
        """
        peak = np.maximum.accumulate(equity)
        with np.errstate(divide="ignore", invalid="ignore"):
            dd_pct = np.where(peak > 0, (peak - equity) / peak * 100.0, 0.0)
        return float(np.max(dd_pct))

    # ── Curve sampling for fan chart ──────────────────────────────────────

    def _sample_curves_stride(
        self,
        equity_matrix: NDArray[np.float64],
        max_curves: int,
    ) -> NDArray[np.float64]:
        """Select every Nth curve.  Deterministic."""
        n = equity_matrix.shape[0]
        if n <= max_curves:
            return equity_matrix.copy()
        stride = max(1, n // max_curves)
        indices = np.arange(0, n, stride)[:max_curves]
        return equity_matrix[indices]

    def _sample_curves_reservoir(
        self,
        equity_matrix: NDArray[np.float64],
        max_curves: int,
        rng: np.random.Generator,
    ) -> NDArray[np.float64]:
        """Vitter's Algorithm R — unbiased uniform sampling."""
        n = equity_matrix.shape[0]
        if n <= max_curves:
            return equity_matrix.copy()
        reservoir = equity_matrix[:max_curves].copy()
        for i in range(max_curves, n):
            j = int(rng.integers(0, i + 1))
            if j < max_curves:
                reservoir[j] = equity_matrix[i]
        return reservoir

    # ── Persistence (Task 9.1) ────────────────────────────────────────────

    def _persist_result(self, result: MonteCarloResult, bar_size: str | None) -> bool:
        """Persist MC result to ``strategy_registry.sqlite``.

        Returns ``True`` on successful INSERT, ``False`` on any
        ``sqlite3.Error`` (non-fatal: logged, never raised).
        """
        if self._registry_db_path is None:
            return False

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS monte_carlo_results ("
                "  run_id TEXT PRIMARY KEY,"
                "  strategy_name TEXT NOT NULL,"
                "  method TEXT NOT NULL,"
                "  equity_mode TEXT NOT NULL,"
                "  input_mode TEXT NOT NULL,"
                "  n_iterations INTEGER NOT NULL,"
                "  n_trades INTEGER NOT NULL,"
                "  initial_capital REAL NOT NULL,"
                "  percentile_config TEXT NOT NULL,"
                "  ruin_thresholds_config TEXT NOT NULL,"
                "  percentile_results TEXT NOT NULL,"
                "  ruin_probabilities TEXT NOT NULL,"
                "  drawdown_distribution TEXT NOT NULL,"
                "  original_metrics TEXT NOT NULL,"
                "  summary_stats TEXT NOT NULL,"
                "  bar_size TEXT,"
                "  created_at TEXT NOT NULL"
                ")"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_mc_strategy ON monte_carlo_results(strategy_name)")

            # Serialize complex fields to JSON
            pct_json = json.dumps(
                {
                    metric: {str(k): v for k, v in pct_dict.items()}
                    for metric, pct_dict in result.percentile_results.items()
                }
            )
            ruin_json = json.dumps(
                [{"threshold_pct": rp.threshold_pct, "probability": rp.probability} for rp in result.ruin_probabilities]
            )

            with conn:
                conn.execute(
                    "INSERT INTO monte_carlo_results ("
                    "  run_id, strategy_name, method, equity_mode, input_mode,"
                    "  n_iterations, n_trades, initial_capital,"
                    "  percentile_config, ruin_thresholds_config,"
                    "  percentile_results, ruin_probabilities,"
                    "  drawdown_distribution, original_metrics, summary_stats,"
                    "  bar_size, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        result.run_id,
                        result.strategy_name,
                        result.method,
                        result.equity_mode,
                        result.input_mode,
                        result.n_iterations,
                        result.n_trades,
                        result.initial_capital,
                        json.dumps(result.percentiles_config),
                        json.dumps(result.ruin_thresholds_config),
                        pct_json,
                        ruin_json,
                        json.dumps(result.drawdown_distribution.model_dump()),
                        json.dumps(result.original_metrics),
                        json.dumps(result.summary_stats),
                        bar_size,
                        result.created_at,
                    ),
                )
            return True
        except sqlite3.Error:
            logger.error(
                "Failed to persist MC result for strategy %s",
                result.strategy_name,
                exc_info=True,
                extra=_DOMAIN,
            )
            return False
        finally:
            if conn is not None:
                conn.close()

    # ── Chart generation (Task 9.2) ───────────────────────────────────────

    def _generate_charts(  # noqa: PLR0912, PLR0915
        self,
        result: MonteCarloResult,
        original_equity: NDArray[np.float64],
        sampled_curves: NDArray[np.float64],
        max_dd_array: NDArray[np.float64],
        show_best_worst: int,
    ) -> list[str]:
        """Generate equity fan chart and drawdown histogram via Plotly.

        Returns a list of generated file paths (relative strings).
        Gracefully degrades: plotly unavailable -> skip all; kaleido
        unavailable -> skip PNG, keep HTML.
        """
        if self._output_dir is None:
            return []

        try:
            import plotly.graph_objects as go
            import plotly.io as pio
        except ImportError:
            logger.warning("plotly not installed; skipping chart generation", extra=_DOMAIN)
            return []

        chart_dir = self._output_dir / "research" / "reports" / result.strategy_name / "monte_carlo"
        chart_dir.mkdir(parents=True, exist_ok=True)

        generated: list[str] = []
        sname = result.strategy_name

        # ── Equity fan chart ──────────────────────────────────────────────
        fig_fan = go.Figure()
        x_axis = (
            list(range(sampled_curves.shape[1])) if sampled_curves.shape[0] > 0 else list(range(len(original_equity)))
        )

        # Layer 1: individual iteration curves (capped at 200)
        n_show = min(sampled_curves.shape[0], 200)
        if n_show > 0:
            stride = max(1, sampled_curves.shape[0] // n_show)
            for line_idx, data_idx in enumerate(range(0, sampled_curves.shape[0], stride)):
                if line_idx >= n_show:
                    break
                fig_fan.add_trace(
                    go.Scatter(
                        x=x_axis,
                        y=sampled_curves[data_idx].tolist(),
                        mode="lines",
                        line={"color": "rgba(100,149,237,0.05)", "width": 0.5},
                        showlegend=False,
                        hoverinfo="skip",
                    )
                )

        # Layer 2: percentile bands
        if sampled_curves.shape[0] > 0:
            pct_5 = np.percentile(sampled_curves, 5, axis=0)
            pct_25 = np.percentile(sampled_curves, 25, axis=0)
            pct_75 = np.percentile(sampled_curves, 75, axis=0)
            pct_95 = np.percentile(sampled_curves, 95, axis=0)
            # 5th-95th band
            fig_fan.add_trace(
                go.Scatter(
                    x=x_axis,
                    y=pct_95.tolist(),
                    mode="lines",
                    line={"width": 0},
                    showlegend=False,
                    hoverinfo="skip",
                )
            )
            fig_fan.add_trace(
                go.Scatter(
                    x=x_axis,
                    y=pct_5.tolist(),
                    mode="lines",
                    fill="tonexty",
                    fillcolor="rgba(100,149,237,0.15)",
                    line={"width": 0},
                    name="5th-95th pct",
                    hoverinfo="skip",
                )
            )
            # 25th-75th band
            fig_fan.add_trace(
                go.Scatter(
                    x=x_axis,
                    y=pct_75.tolist(),
                    mode="lines",
                    line={"width": 0},
                    showlegend=False,
                    hoverinfo="skip",
                )
            )
            fig_fan.add_trace(
                go.Scatter(
                    x=x_axis,
                    y=pct_25.tolist(),
                    mode="lines",
                    fill="tonexty",
                    fillcolor="rgba(100,149,237,0.30)",
                    line={"width": 0},
                    name="25th-75th pct",
                    hoverinfo="skip",
                )
            )
            # Layer 3: median line
            pct_50 = np.percentile(sampled_curves, 50, axis=0)
            fig_fan.add_trace(
                go.Scatter(
                    x=x_axis,
                    y=pct_50.tolist(),
                    mode="lines",
                    line={"color": "rgba(30,60,180,0.7)", "width": 1.5},
                    name="Median (50th pct)",
                )
            )

        # Layer 4/5: best/worst curves
        if show_best_worst > 0 and sampled_curves.shape[0] > 0:
            final_vals = sampled_curves[:, -1]
            sorted_idx = np.argsort(final_vals)
            worst_idx = sorted_idx[:show_best_worst]
            best_idx = sorted_idx[-show_best_worst:]
            for i, wi in enumerate(worst_idx):
                fig_fan.add_trace(
                    go.Scatter(
                        x=x_axis,
                        y=sampled_curves[wi].tolist(),
                        mode="lines",
                        line={"color": "rgba(220,50,50,0.6)", "width": 1.5},
                        name=f"Worst {show_best_worst}" if i == 0 else None,
                        showlegend=(i == 0),
                    )
                )
            for i, bi in enumerate(best_idx):
                fig_fan.add_trace(
                    go.Scatter(
                        x=x_axis,
                        y=sampled_curves[bi].tolist(),
                        mode="lines",
                        line={"color": "rgba(50,180,50,0.6)", "width": 1.5},
                        name=f"Best {show_best_worst}" if i == 0 else None,
                        showlegend=(i == 0),
                    )
                )

        # Layer 6: original curve
        fig_fan.add_trace(
            go.Scatter(
                x=list(range(len(original_equity))),
                y=original_equity.tolist(),
                mode="lines",
                line={"color": "rgba(255,140,0,0.9)", "width": 2.5},
                name="Original",
            )
        )

        fig_fan.update_layout(
            title=f"Monte Carlo Equity Fan Chart - {sname}",
            xaxis_title="Bar Index",
            yaxis_title="Equity",
            template="plotly_white",
        )

        fan_html = chart_dir / f"mc_equity_fan_{sname}.html"
        fan_png = chart_dir / f"mc_equity_fan_{sname}.png"
        pio.write_html(fig_fan, str(fan_html))
        generated.append(str(fan_html.relative_to(self._output_dir)))

        try:
            fig_fan.write_image(str(fan_png), width=1200, height=700)
            generated.append(str(fan_png.relative_to(self._output_dir)))
        except (ValueError, OSError, RuntimeError):
            logger.warning("PNG export failed (kaleido not installed?); skipping PNG for fan chart", extra=_DOMAIN)

        # ── Drawdown distribution histogram ───────────────────────────────
        fig_dd = go.Figure()
        valid_dd_vals = max_dd_array[np.isfinite(max_dd_array)]
        if len(valid_dd_vals) > 0:
            fig_dd.add_trace(
                go.Histogram(
                    x=valid_dd_vals.tolist(),
                    nbinsx=50,
                    marker_color="rgba(100,149,237,0.7)",
                    name="Max Drawdown %",
                )
            )
            for rp in result.ruin_probabilities:
                fig_dd.add_vline(
                    x=rp.threshold_pct,
                    line_dash="dash",
                    line_color="red",
                    annotation_text=f"{rp.threshold_pct:.0f}% (p={rp.probability:.2f})",
                )

        fig_dd.update_layout(
            title=f"Drawdown Distribution - {sname}",
            xaxis_title="Max Drawdown (%)",
            yaxis_title="Count",
            template="plotly_white",
        )

        dd_html = chart_dir / f"mc_drawdown_dist_{sname}.html"
        dd_png = chart_dir / f"mc_drawdown_dist_{sname}.png"
        pio.write_html(fig_dd, str(dd_html))
        generated.append(str(dd_html.relative_to(self._output_dir)))

        try:
            fig_dd.write_image(str(dd_png), width=1200, height=700)
            generated.append(str(dd_png.relative_to(self._output_dir)))
        except (ValueError, OSError, RuntimeError):
            logger.warning("PNG export failed; skipping PNG for drawdown chart", extra=_DOMAIN)

        return generated

    # ── Report generation (Task 9.3) ──────────────────────────────────────

    def _generate_report(self, result: MonteCarloResult, has_png: bool) -> str | None:  # noqa: PLR0915
        """Generate a Markdown sub-report for the MC simulation run.

        Returns the report path relative to ``output_dir``, or ``None``
        on failure.
        """
        if self._output_dir is None:
            return None

        report_dir = self._output_dir / "research" / "reports" / result.strategy_name / "monte_carlo"
        report_dir.mkdir(parents=True, exist_ok=True)
        report_path = report_dir / "monte_carlo_report.md"

        lines: list[str] = []

        # ── Config summary ────────────────────────────────────────────────
        lines.append(f"### Monte Carlo Simulation Report - {result.strategy_name}")
        lines.append("")
        lines.append(f"**Run ID**: {result.run_id}  ")
        lines.append(f"**Method**: {result.method}  ")
        lines.append(f"**Equity Mode**: {result.equity_mode}  ")
        lines.append(f"**Input Mode**: {result.input_mode}  ")
        lines.append(f"**Iterations**: {result.n_iterations}  ")
        lines.append(f"**Data Points**: {result.n_trades}  ")
        lines.append(f"**Initial Capital**: {result.initial_capital:.2f}  ")
        lines.append(f"**Duration**: {result.duration_seconds:.2f}s  ")
        lines.append(f"**Created**: {result.created_at}  ")
        lines.append("")

        # ── Confidence interval table ─────────────────────────────────────
        lines.append("#### Confidence Intervals")
        lines.append("")

        pct_cols = result.percentiles_config
        header = "| Metric | Original Backtest | " + " | ".join(f"P{p:.0f}" for p in pct_cols) + " |"
        sep = "|---|---|" + "|".join("---" for _ in pct_cols) + "|"
        lines.append(header)
        lines.append(sep)

        # Determine which metrics to show
        metrics_to_show = list(result.percentile_results.keys())
        trade_only = {"win_rate", "profit_factor", "num_trades"}
        if result.input_mode == "daily_equity":
            metrics_to_show = [m for m in metrics_to_show if m not in trade_only]

        for metric in metrics_to_show:
            orig_val = result.original_metrics.get(metric)
            orig_str = _format_metric(metric, orig_val)
            pct_dict = result.percentile_results.get(metric, {})
            pct_strs = [_format_metric(metric, pct_dict.get(p)) for p in pct_cols]
            lines.append(f"| {metric} | {orig_str} | " + " | ".join(pct_strs) + " |")

        lines.append("")

        # ── Risk-of-ruin table ────────────────────────────────────────────
        lines.append("#### Risk of Ruin")
        lines.append("")
        lines.append("| Drawdown Threshold | Probability |")
        lines.append("|---|---|")
        lines.extend(f"| {rp.threshold_pct:.2f}% | {rp.probability:.4f} |" for rp in result.ruin_probabilities)
        lines.append("")

        # ── Drawdown distribution ─────────────────────────────────────────
        lines.append("#### Drawdown Distribution")
        lines.append("")
        dd = result.drawdown_distribution
        lines.append("| Statistic | Value |")
        lines.append("|---|---|")
        lines.append(f"| Mean | {_fmt_pct(dd.mean)} |")
        lines.append(f"| Std | {_fmt_pct(dd.std)} |")
        lines.append(f"| Median | {_fmt_pct(dd.median)} |")
        lines.append(f"| IQR Low (25th) | {_fmt_pct(dd.iqr_low)} |")
        lines.append(f"| IQR High (75th) | {_fmt_pct(dd.iqr_high)} |")
        lines.append(f"| Min | {_fmt_pct(dd.min_dd)} |")
        lines.append(f"| Max | {_fmt_pct(dd.max_dd)} |")
        lines.append("")

        # ── Chart links ───────────────────────────────────────────────────
        lines.append("#### Charts")
        lines.append("")
        if has_png:
            lines.append(f"![Equity Fan Chart](mc_equity_fan_{result.strategy_name}.png)")
            lines.append("")
            lines.append(f"![Drawdown Distribution](mc_drawdown_dist_{result.strategy_name}.png)")
        else:
            lines.append("Chart images unavailable (headless renderer not installed).")
        lines.append("")

        report_path.write_text("\n".join(lines), encoding="utf-8")
        return str(report_path.relative_to(self._output_dir))

    # ── Main orchestration ────────────────────────────────────────────────

    def run(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        trade_pnls: NDArray[np.float64] | None = None,
        trade_records: NDArray[np.float64] | None = None,
        daily_equity: NDArray[np.float64] | None = None,
        method: str = "bootstrap",
        n_iterations: int = 1000,
        equity_mode: str = "additive",
        initial_capital: float = 100_000.0,
        percentiles: list[float] | None = None,
        ruin_thresholds_pct: list[float] | None = None,
        block_size: int = 10,
        distribution: str = "normal",
        random_seed: int | None = None,
        bar_size: str | None = None,
        strategy_name: str = "unnamed",
        show_best_worst: int = 5,
        curve_sample_method: str = "stride",
    ) -> MonteCarloResult:
        """Run a Monte Carlo simulation and return a structured result.

        Parameters are documented in the class-level docstring and the
        design document (``design.md`` §Components and Interfaces).
        """
        start_time = time.perf_counter()

        # ── Run-level parameter validation ────────────────────────────────
        if method not in _VALID_METHODS:
            msg = f"Invalid method {method!r}. Must be one of {sorted(_VALID_METHODS)}"
            raise ValueError(msg)

        if method == "parametric" and distribution not in _VALID_DISTRIBUTIONS:
            msg = f"Invalid distribution {distribution!r}. Must be one of {sorted(_VALID_DISTRIBUTIONS)}"
            raise ValueError(msg)

        if curve_sample_method not in _VALID_SAMPLE_METHODS:
            msg = f"Invalid curve_sample_method {curve_sample_method!r}. Must be one of {sorted(_VALID_SAMPLE_METHODS)}"
            raise ValueError(msg)

        if bar_size is not None and bar_size not in VALID_BAR_SIZES:
            msg = f"Invalid bar_size {bar_size!r}. Must be one of VALID_BAR_SIZES"
            raise ValueError(msg)

        # Apply defaults
        if percentiles is None:
            percentiles = list(_DEFAULT_PERCENTILES)
        if ruin_thresholds_pct is None:
            ruin_thresholds_pct = list(_DEFAULT_RUIN_THRESHOLDS)

        # ── Data validation ───────────────────────────────────────────────
        data_pool, input_mode, return_pcts = self._validate_inputs(
            trade_pnls,
            trade_records,
            daily_equity,
            equity_mode,
            n_iterations,
            initial_capital,
            percentiles,
            ruin_thresholds_pct,
            block_size,
        )

        # ── Effective initial capital ─────────────────────────────────────
        if input_mode == "daily_equity" and daily_equity is not None:
            effective_capital = float(daily_equity[0])
        else:
            effective_capital = initial_capital

        # ── Bars per year ─────────────────────────────────────────────────
        minutes_per_bar = BAR_SIZE_MINUTES.get(bar_size, 5.0) if bar_size else 5.0
        trading_minutes_per_day = 390.0
        bars_per_year = (trading_minutes_per_day / minutes_per_bar) * TRADING_DAYS_PER_YEAR

        # ── RNG ───────────────────────────────────────────────────────────
        rng = np.random.default_rng(random_seed)

        # ── Original baseline metrics ─────────────────────────────────────
        if input_mode == "trades":
            original_equity = self._reconstruct_equity(data_pool, effective_capital, equity_mode)
            orig_pnls: NDArray[np.float64] | None = data_pool if equity_mode == "additive" else np.diff(original_equity)
            orig_records = trade_records
        else:
            original_equity = np.asarray(daily_equity, dtype=np.float64)
            orig_pnls = None
            orig_records = None

        calculator = MetricsCalculator()
        original_metrics_raw = calculator.compute_all(
            original_equity,
            orig_pnls,
            orig_records,
            minutes_per_bar,
        )

        # ── Clamp show_best_worst ─────────────────────────────────────────
        show_best_worst = max(show_best_worst, 0)
        half_iter = n_iterations // 2
        if show_best_worst > half_iter:
            logger.warning(
                "show_best_worst=%d exceeds n_iterations/2=%d, clamping",
                show_best_worst,
                half_iter,
                extra=_DOMAIN,
            )
            show_best_worst = half_iter

        # ── Chunk sizing ──────────────────────────────────────────────────
        n_data_points = len(data_pool)
        memory_estimate = n_iterations * (n_data_points + 1) * 8
        chunked = memory_estimate > _CHUNK_MEMORY_LIMIT
        if chunked:
            chunk_size = max(1, _CHUNK_MEMORY_LIMIT // ((n_data_points + 1) * 8))
            n_chunks = math.ceil(n_iterations / chunk_size)
            logger.info(
                "Chunked mode: %d chunks of %d iterations",
                n_chunks,
                chunk_size,
                extra=_DOMAIN,
            )
        else:
            chunk_size = n_iterations
            n_chunks = 1

        # ── Pre-allocate per-iteration 1-D arrays ─────────────────────────
        metrics_to_compute = _MC_METRICS_TRADE if input_mode == "trades" else _MC_METRICS_DAILY
        metric_arrays: dict[str, NDArray[np.float64]] = {
            name: np.full(n_iterations, float("nan"), dtype=np.float64) for name in metrics_to_compute
        }
        max_dd_array: NDArray[np.float64] = np.full(n_iterations, float("nan"), dtype=np.float64)
        final_equity_array: NDArray[np.float64] = np.full(n_iterations, float("nan"), dtype=np.float64)

        # ── Method dispatch ───────────────────────────────────────────────
        resample_map: dict[str, object] = {
            "permutation": lambda d, r: self._resample_permutation(d, r),
            "bootstrap": lambda d, r: self._resample_bootstrap(d, r),
            "block_bootstrap": lambda d, r: self._resample_block_bootstrap(d, r, block_size),
            "parametric": lambda d, r: self._resample_parametric(d, r, distribution),
        }
        resample_fn = resample_map[method]

        # ── Sampled equity curves for fan chart ───────────────────────────
        sampled_curves: list[NDArray[np.float64]] = []

        # ── Main iteration loop ───────────────────────────────────────────
        n_failures = 0
        for chunk_idx in range(n_chunks):
            chunk_start = chunk_idx * chunk_size
            chunk_end = min(chunk_start + chunk_size, n_iterations)
            actual_chunk = chunk_end - chunk_start

            equity_chunk = np.empty((actual_chunk, n_data_points + 1), dtype=np.float64)

            for i in range(actual_chunk):
                global_idx = chunk_start + i
                shuffled = resample_fn(data_pool, rng)  # type: ignore[operator]

                equity_i = self._reconstruct_equity(shuffled, effective_capital, equity_mode)
                equity_chunk[i] = equity_i

                # Effective PnLs for trade-level metrics
                if input_mode == "trades":
                    eff_pnls: NDArray[np.float64] | None = shuffled if equity_mode == "additive" else np.diff(equity_i)
                else:
                    eff_pnls = None

                try:
                    metrics_i = self._compute_iteration_metrics(
                        equity_i,
                        eff_pnls,
                        bars_per_year,
                        input_mode,
                    )
                    dd_i = self._compute_max_drawdown_from_peak(equity_i)
                except Exception:
                    n_failures += 1
                    final_equity_array[global_idx] = float("nan")
                    continue

                for name in metrics_to_compute:
                    metric_arrays[name][global_idx] = metrics_i.get(name, float("nan"))
                max_dd_array[global_idx] = dd_i
                final_equity_array[global_idx] = equity_i[-1]

            # Sample curves from this chunk
            if curve_sample_method == "reservoir":
                sampled_curves.append(
                    self._sample_curves_reservoir(equity_chunk, _MAX_SAMPLED_CURVES, rng),
                )
            else:
                sampled_curves.append(
                    self._sample_curves_stride(equity_chunk, _MAX_SAMPLED_CURVES),
                )

            # Timing estimate after first chunk for large runs
            if chunk_idx == 0 and n_iterations > _ITERATION_WARNING_THRESHOLD:
                elapsed_first = time.perf_counter() - start_time
                logger.warning(
                    "Timing estimate: %d iterations may take ~%.1f seconds",
                    n_iterations,
                    elapsed_first * n_chunks,
                    extra=_DOMAIN,
                )

        # ── Failure rate check ────────────────────────────────────────────
        if n_failures > n_iterations * 0.1:
            msg = f">{n_failures}/{n_iterations} iterations ({n_failures / n_iterations:.1%}) failed metric computation"
            raise RuntimeError(msg)

        # ── Aggregation (Task 6.5) ────────────────────────────────────────

        # Percentiles
        percentile_results: dict[str, dict[float, float | None]] = {}
        for name in metrics_to_compute:
            arr = metric_arrays[name]
            valid = arr[np.isfinite(arr)]
            if len(valid) == 0:
                percentile_results[name] = dict.fromkeys(percentiles)
            else:
                pct_values = np.percentile(valid, percentiles)
                percentile_results[name] = {p: float(v) for p, v in zip(percentiles, pct_values, strict=True)}

        if n_iterations < 100 and any(p < 5.0 or p > 95.0 for p in percentiles):  # noqa: PLR2004
            logger.warning(
                "Low iteration count (%d) may produce unreliable extreme percentiles",
                n_iterations,
                extra=_DOMAIN,
            )

        # Ruin probabilities
        ruin_probs: list[RuinProbability] = []
        valid_dd = max_dd_array[np.isfinite(max_dd_array)]
        for threshold in ruin_thresholds_pct:
            prob = float(np.sum(valid_dd >= threshold)) / len(valid_dd) if len(valid_dd) > 0 else 0.0
            ruin_probs.append(RuinProbability(threshold_pct=threshold, probability=prob))

        # Drawdown distribution
        if len(valid_dd) == 0:
            dd_dist = DrawdownDistribution()
        else:
            dd_dist = DrawdownDistribution(
                mean=float(np.mean(valid_dd)),
                std=float(np.std(valid_dd, ddof=1)) if len(valid_dd) >= 2 else None,  # noqa: PLR2004
                median=float(np.median(valid_dd)),
                iqr_low=float(np.percentile(valid_dd, 25)),
                iqr_high=float(np.percentile(valid_dd, 75)),
                min_dd=float(np.min(valid_dd)),
                max_dd=float(np.max(valid_dd)),
            )

        # Summary stats
        summary_stats: dict[str, dict[str, float | None]] = {}
        for name in metrics_to_compute:
            arr = metric_arrays[name]
            valid = arr[np.isfinite(arr)]
            if len(valid) == 0:
                summary_stats[name] = {"mean": None, "std": None}
            else:
                summary_stats[name] = {
                    "mean": float(np.mean(valid)),
                    "std": float(np.std(valid, ddof=1)) if len(valid) >= 2 else None,  # noqa: PLR2004
                }
        valid_final = final_equity_array[np.isfinite(final_equity_array)]
        if len(valid_final) > 0:
            summary_stats["final_equity"] = {
                "mean": float(np.mean(valid_final)),
                "std": float(np.std(valid_final, ddof=1)) if len(valid_final) >= 2 else None,  # noqa: PLR2004
            }

        # ── Build result model ────────────────────────────────────────────
        elapsed = time.perf_counter() - start_time

        original_metrics_cleaned: dict[str, float | None] = {
            k: (None if isinstance(v, float) and (math.isnan(v) or math.isinf(v)) else v)
            for k, v in original_metrics_raw.items()
        }

        result = MonteCarloResult(
            run_id=str(uuid.uuid4()),
            strategy_name=strategy_name,
            method=method,  # type: ignore[arg-type]
            equity_mode=equity_mode,  # type: ignore[arg-type]
            input_mode=input_mode,  # type: ignore[arg-type]
            n_iterations=n_iterations,
            n_trades=n_data_points,
            initial_capital=effective_capital,
            percentiles_config=list(percentiles),
            ruin_thresholds_config=list(ruin_thresholds_pct),
            percentile_results=percentile_results,
            ruin_probabilities=ruin_probs,
            drawdown_distribution=dd_dist,
            original_metrics=original_metrics_cleaned,
            summary_stats=summary_stats,
            chart_paths=[],
            report_path=None,
            persisted=False,
            duration_seconds=elapsed,
            created_at=datetime.now(UTC).isoformat(),
        )

        # ── Layer 3: Persistence, charts, report ─────────────────────────
        persisted = False
        if self._registry_db_path is not None:
            persisted = self._persist_result(result, bar_size)

        generated_chart_paths: list[str] = []
        report_path_str: str | None = None
        if self._output_dir is not None:
            # Concatenate sampled curves from all chunks
            if sampled_curves:
                all_sampled = np.concatenate(sampled_curves, axis=0)
                if curve_sample_method == "reservoir":
                    all_sampled = self._sample_curves_reservoir(all_sampled, _MAX_SAMPLED_CURVES, rng)
                else:
                    all_sampled = self._sample_curves_stride(all_sampled, _MAX_SAMPLED_CURVES)
            else:
                all_sampled = np.empty((0, n_data_points + 1), dtype=np.float64)

            generated_chart_paths = self._generate_charts(
                result,
                original_equity,
                all_sampled,
                max_dd_array,
                show_best_worst,
            )
            has_png = any(p.endswith(".png") for p in generated_chart_paths)
            report_path_str = self._generate_report(result, has_png)

        # Update frozen result with Layer 3 outputs
        result = result.model_copy(
            update={
                "persisted": persisted,
                "chart_paths": generated_chart_paths,
                "report_path": report_path_str,
            },
        )

        logger.info(
            "MC simulation complete: %d iterations, method=%s, duration=%.2fs",
            n_iterations,
            method,
            elapsed,
            extra=_DOMAIN,
        )

        return result


# ═══════════════════════════════════════════════════════════════════════════════
# Module-level helper — trade data regeneration from Strategy Registry
# ═══════════════════════════════════════════════════════════════════════════════


def _regenerate_trade_data(  # noqa: PLR0912, PLR0915
    strategy_name: str,
    system_config: object,
    parquet_store: object,
    registry_db_path: Path,
    implementations_dir: Path | None = None,
    symbol: str | None = None,
    sec_type: str = "STK",
) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, NDArray[np.float64] | None, str]:
    """Regenerate trade data by re-running a strategy from Registry DB params.

    This is a module-level function — NOT a method on ``MonteCarloSimulator``.
    The simulator class has zero knowledge of registries, ParquetStore, or
    VectorbtAdapter.  This function bridges the CLI/pipeline world to the
    simulator by loading parameters, price data, and running a single-pass
    backtest.

    Parameters
    ----------
    strategy_name:
        Registry-registered strategy name (validated against
        ``_STRATEGY_NAME_PATTERN``).
    system_config:
        ``SystemConfig`` instance providing ``backtest`` commission/slippage
        configuration.  Typed as ``object`` to avoid a module-level import
        from ``src.core.config``.
    parquet_store:
        ``ParquetStore`` instance for loading OHLCV data.  Typed as
        ``object`` for the same import-avoidance reason.
    registry_db_path:
        Absolute path to ``strategy_registry.sqlite``.
    implementations_dir:
        Directory containing strategy ``.py`` files.  ``None`` defaults to
        ``src/strategy/implementations``.
    symbol:
        Ticker symbol to load data for.  If ``None``, the function queries
        the ``pipeline_candidates`` table for the most recent winning symbol.
    sec_type:
        IBKR security type string.

    Returns
    -------
    tuple[NDArray, NDArray | None, NDArray | None, str]
        ``(equity_curve, trade_pnls, trade_records, bar_size)``

    Raises
    ------
    MonteCarloError
        If the strategy name is invalid, not found, produces zero trades,
        or the symbol cannot be determined.
    """
    from pathlib import Path as _Path  # runtime import for default path construction

    from src.backtest.vectorbt_screener import VectorbtAdapter
    from src.strategy.validation_gate import load_strategy_class

    if implementations_dir is None:
        implementations_dir = _Path("src/strategy/implementations")

    # ── Validate strategy name ────────────────────────────────────────────
    if not NAME_PATTERN.match(strategy_name) or len(strategy_name) > NAME_MAX_LENGTH:
        raise MonteCarloError(
            f"Invalid strategy name '{strategy_name}'. Must match pattern: {NAME_PATTERN.pattern}"
            f" (max {NAME_MAX_LENGTH} chars)"
        )

    # ── Query Registry DB ─────────────────────────────────────────────────
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(str(registry_db_path))
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()

        cursor.execute(
            "SELECT optimized_parameters, metrics_json, source_hash FROM strategies WHERE strategy_name = ?",
            (strategy_name,),
        )
        row = cursor.fetchone()

        if row is None:
            cursor.execute("SELECT strategy_name FROM strategies ORDER BY strategy_name")
            available = [r[0] for r in cursor.fetchall()]
            raise MonteCarloError(
                f"Strategy '{strategy_name}' not found in registry. Available strategies: {available}"
            )

        # ── Parse optimized parameters ────────────────────────────────────
        raw_params = row["optimized_parameters"]
        if raw_params is None:
            raise MonteCarloError(
                f"Strategy '{strategy_name}' has no optimized parameters. Run a parameter sweep first."
            )
        try:
            parameters: dict[str, float] = json.loads(raw_params)
        except (json.JSONDecodeError, TypeError) as exc:
            raise MonteCarloError(f"Strategy '{strategy_name}' has invalid optimized_parameters JSON: {exc}") from exc

        # ── Extract bar_size from metrics_json ────────────────────────────
        raw_metrics = row["metrics_json"]
        bar_size = "5 mins"  # default fallback
        if raw_metrics:
            try:
                metrics_data = json.loads(raw_metrics)
                if isinstance(metrics_data, dict) and "bar_size" in metrics_data:
                    bar_size = metrics_data["bar_size"]
                else:
                    logger.warning(
                        "Strategy '%s' metrics_json missing 'bar_size'; using default '%s'",
                        strategy_name,
                        bar_size,
                        extra=_DOMAIN,
                    )
            except (json.JSONDecodeError, TypeError):
                logger.warning(
                    "Strategy '%s' metrics_json unparseable; using default bar_size '%s'",
                    strategy_name,
                    bar_size,
                    extra=_DOMAIN,
                )

        # ── Resolve symbol from DB if not provided ────────────────────────
        if symbol is None:
            symbol = _resolve_symbol_from_db(cursor, strategy_name)

    finally:
        if conn is not None:
            conn.close()

    # ── Load strategy class ───────────────────────────────────────────────
    module_path = implementations_dir / f"{strategy_name}.py"
    try:
        strategy_class = load_strategy_class(module_path)
    except (FileNotFoundError, ImportError, TypeError) as exc:
        raise MonteCarloError(f"Failed to load strategy class from '{module_path}': {exc}") from exc

    # ── Extract parameter_space from strategy class ───────────────────────
    from src.backtest.parameter_sweep import ParameterSpace

    raw_space = getattr(strategy_class, "parameter_space", None)
    if raw_space is None:
        raise MonteCarloError(
            f"Strategy class '{getattr(strategy_class, '__name__', '?')}' has no 'parameter_space' attribute."
        )
    if isinstance(raw_space, ParameterSpace):
        parameter_space = raw_space
    elif isinstance(raw_space, dict):
        parameter_space = ParameterSpace.model_validate(raw_space)
    else:
        raise MonteCarloError(f"parameter_space must be ParameterSpace or dict, got {type(raw_space).__name__}")

    # ── Load price data ───────────────────────────────────────────────────
    df = parquet_store.read(symbol=symbol, sec_type=sec_type, bar_size=bar_size)  # type: ignore[union-attr]
    if df is None:
        raise MonteCarloError(
            f"No data available for {symbol} ({sec_type}, {bar_size}). "
            f'Run: research.py download --symbols {symbol} --bar-size "{bar_size}" --sec-type {sec_type}'
        )

    price_data: dict[str, NDArray[np.float64]] = {
        "open": df["open"].to_numpy(dtype=np.float64),
        "high": df["high"].to_numpy(dtype=np.float64),
        "low": df["low"].to_numpy(dtype=np.float64),
        "close": df["close"].to_numpy(dtype=np.float64),
        "volume": df["volume"].to_numpy(dtype=np.float64),
    }

    # ── Build adapter and execute simulation ──────────────────────────────
    backtest_cfg = system_config.backtest  # type: ignore[union-attr]
    cost_cfg = backtest_cfg.transaction_costs.get("equities", None)
    adapter = VectorbtAdapter(
        slippage_bps=float(backtest_cfg.default_slippage_bps),
        commission_rate=cost_cfg.rate if cost_cfg else 0.005,
        commission_minimum=cost_cfg.minimum if cost_cfg else 1.0,
        commission_maximum_pct=cost_cfg.maximum_pct if cost_cfg else 0.5,
        commission_model=cost_cfg.model if cost_cfg else "per_share",
    )

    equity_curves, trade_pnls_list, trade_records_list = adapter.execute_vectorized(
        price_data,
        [parameters],
        parameter_space.indicators,
        parameter_space.entry_rule,
        parameter_space.exit_rule,
        short_entry_rule=parameter_space.short_entry_rule,
        short_exit_rule=parameter_space.short_exit_rule,
    )

    # ── Extract single-column results ─────────────────────────────────────
    if equity_curves.shape[1] == 0:
        raise MonteCarloError(
            f"Strategy '{strategy_name}' produced no simulation output for {symbol} ({bar_size}). "
            f"Check that the parameter_space indicators and rules are valid."
        )

    equity_curve_1d = equity_curves[:, 0]
    trade_pnls_1d = trade_pnls_list[0] if trade_pnls_list else None
    trade_records_1d = trade_records_list[0] if trade_records_list else None

    if trade_pnls_1d is None or len(trade_pnls_1d) == 0:
        raise MonteCarloError(
            f"Strategy '{strategy_name}' produced zero trades for {symbol} ({bar_size}). "
            f"The strategy may need different parameters or a longer data range."
        )

    return equity_curve_1d, trade_pnls_1d, trade_records_1d, bar_size


def _resolve_symbol_from_db(cursor: sqlite3.Cursor, strategy_name: str) -> str:
    """Try to find the symbol for a strategy from pipeline_candidates.

    Falls back to raising ``MonteCarloError`` if the symbol cannot be
    determined.
    """
    # Try pipeline_candidates table (most recent winner)
    try:
        cursor.execute(
            "SELECT c.symbol FROM pipeline_candidates c "
            "JOIN pipeline_runs r ON c.pipeline_id = r.pipeline_id "
            "WHERE r.strategy_name = ? AND c.is_winner = 1 "
            "ORDER BY r.created_at DESC LIMIT 1",
            (strategy_name,),
        )
        row = cursor.fetchone()
        if row is not None:
            return str(row[0])
    except sqlite3.OperationalError:
        # pipeline_candidates table may not exist yet
        pass

    # Try any pipeline_candidates row for this strategy
    try:
        cursor.execute(
            "SELECT c.symbol FROM pipeline_candidates c "
            "JOIN pipeline_runs r ON c.pipeline_id = r.pipeline_id "
            "WHERE r.strategy_name = ? "
            "ORDER BY r.created_at DESC LIMIT 1",
            (strategy_name,),
        )
        row = cursor.fetchone()
        if row is not None:
            return str(row[0])
    except sqlite3.OperationalError:
        pass

    raise MonteCarloError(
        f"Cannot determine symbol for strategy '{strategy_name}'. "
        f"No pipeline run found. Provide the symbol explicitly or use --daily-equity-file."
    )
