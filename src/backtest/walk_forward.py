"""Walk-Forward Analysis orchestrator (Feature 9.4, BT-08).

Partitions historical OHLCV data into sequential in-sample (IS) /
out-of-sample (OOS) window pairs, optimizes strategy parameters on each
IS window via VectorbtAdapter, tests on OOS, computes Walk-Forward
Efficiency (WFE) and parameter drift metrics, and optionally runs a
post-WFA sensitivity pass via SensitivityAnalyzer.

Research-only feature invoked exclusively from ``research.py``.
No live execution path, no async code, no threading.

No imports from src/gateway/, src/execution/, src/dashboard/, or
src/notifications/.
"""

from __future__ import annotations

import inspect
import json
import logging
import math
import sqlite3
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
from pydantic import BaseModel, Field, field_validator

from src.backtest.metrics import METRIC_POLARITY, METRIC_REGISTRY, MetricsCalculator
from src.backtest.parameter_sweep import ParameterSpace, build_param_grid
from src.backtest.sensitivity import SensitivityAnalyzer, SensitivityResult
from src.backtest.vectorbt_screener import VectorbtAdapter
from src.core.const import BAR_SIZE_MINUTES, NAME_MAX_LENGTH, NAME_PATTERN, SYMBOL_PATTERN
from src.core.errors import WalkForwardError


if TYPE_CHECKING:
    import pandas as pd
    from numpy.typing import NDArray

    from src.core.config import SystemConfig


__all__: list[str] = [
    "ParameterDrift",
    "WalkForwardAnalyzer",
    "WalkForwardResult",
    "WindowResult",
]

logger = logging.getLogger(__name__)

# ── Validation patterns ──────────────────────────────────────────────────────
_SYMBOL_PATTERN = SYMBOL_PATTERN
"""Backward-compatible alias — canonical constant is ``SYMBOL_PATTERN`` in ``src.core.const``."""

# ── Valid enumerations ───────────────────────────────────────────────────────
_VALID_BAR_SIZES: frozenset[str] = frozenset(
    {
        "1 min",
        "5 mins",
        "15 mins",
        "30 mins",
        "1 hour",
        "4 hours",
        "1 day",
    }
)
_VALID_MODES: frozenset[str] = frozenset({"rolling", "anchored"})
_VALID_SEC_TYPES: frozenset[str] = frozenset({"STK", "FUT", "OPT", "CASH"})

# ── Partitioning minimums ────────────────────────────────────────────────────
_MIN_IS_BARS: int = 50
_MIN_OOS_BARS: int = 10
_MIN_WINDOWS: int = 2

# ── Domain tag for structured logging ────────────────────────────────────────
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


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
# Custom JSON encoder for NumPy types
# ═══════════════════════════════════════════════════════════════════════════════


class _NumpyJSONEncoder(json.JSONEncoder):
    """JSON encoder handling numpy types and NaN/Inf → null.

    Matches MonteCarloSimulator's serialization pattern, extended to
    handle raw numpy scalars and arrays that may appear in WFA result
    dicts before they are coerced to Python types.
    """

    def default(self, o: object) -> object:
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            v = float(o)
            if math.isnan(v) or math.isinf(v):
                return None
            return v
        if isinstance(o, np.bool_):
            return bool(o)
        if isinstance(o, np.ndarray):
            return o.tolist()
        return super().default(o)


def _nan_safe_json(obj: object) -> str:
    """Serialize *obj* to a JSON string, converting NaN/Inf → null.

    Pre-processes the object tree to replace non-finite floats (including
    ``np.floating`` subclasses that inherit from ``float``) with ``None``
    before encoding.  The ``_NumpyJSONEncoder`` handles remaining numpy
    types (``np.integer``, ``np.bool_``, ``np.ndarray``) that are not
    natively JSON-serializable.
    """
    return json.dumps(_sanitize_for_json(obj), cls=_NumpyJSONEncoder)


def _sanitize_for_json(obj: object) -> object:  # noqa: PLR0911
    """Recursively replace non-finite floats and numpy scalars with JSON-safe types.

    ``np.float64`` inherits from ``float`` on many NumPy versions, so the
    JSON encoder handles it natively without calling ``default()``.  This
    pre-processor ensures NaN/Inf → ``None`` conversion regardless of the
    NumPy version's type hierarchy.
    """
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, np.integer):
        return int(obj)
    if isinstance(obj, np.floating):
        v = float(obj)
        if math.isnan(v) or math.isinf(v):
            return None
        return v
    if isinstance(obj, np.bool_):
        return bool(obj)
    if isinstance(obj, np.ndarray):
        return _sanitize_for_json(obj.tolist())
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


# ═══════════════════════════════════════════════════════════════════════════════
# Pydantic result models
# ═══════════════════════════════════════════════════════════════════════════════


class WindowResult(BaseModel):
    """Result of a single WFA window step.

    Captures IS/OOS bar indices, the optimal parameters selected on the
    IS window, per-window IS and OOS metrics, and the window's completion
    status.  Frozen to prevent accidental mutation after construction.
    """

    model_config = {"frozen": True}

    window_index: int = Field(ge=0)
    is_start: int = Field(ge=0)
    is_end: int = Field(gt=0)
    oos_start: int = Field(ge=0)
    oos_end: int = Field(gt=0)
    optimal_params: dict[str, float] | None = None
    is_metrics: dict[str, float | None] = Field(default_factory=dict)
    oos_metrics: dict[str, float | None] = Field(default_factory=dict)
    status: str  # "completed" | "no_valid_params" | "oos_too_short" | "error"
    error_message: str | None = None


class ParameterDrift(BaseModel):
    """Drift metrics for a single parameter across WFA windows.

    Tracks how optimal parameter values change from window to window.
    High drift indicates overfitting or regime sensitivity.  All
    nullable float fields use ``_nan_to_none`` to coerce NaN/Inf to
    ``None`` for safe JSON serialization.
    """

    model_config = {"frozen": True}

    param_name: str
    values: list[float] = Field(default_factory=list)
    std_dev: float | None = None
    max_change: float | None = None
    drift_coefficient: float | None = None

    @field_validator("std_dev", "max_change", "drift_coefficient", mode="before")
    @classmethod
    def _nan_to_none(cls, v: object) -> object:
        return _nan_to_none(v)


class WalkForwardResult(BaseModel):
    """Complete walk-forward analysis result.

    Frozen Pydantic model returned by ``WalkForwardAnalyzer.run()``.
    Follows the MonteCarloResult pattern: NaN fields stored as ``None``,
    frozen for immutability, full audit trail via per-window details.
    """

    model_config = {"frozen": True}

    wfa_id: str
    strategy_name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    symbol: str = Field(min_length=1, pattern=r"^[A-Z0-9._]+$")
    bar_size: str
    sec_type: str
    mode: str  # "rolling" | "anchored"
    is_bars: int = Field(ge=50)
    oos_bars: int = Field(ge=10)
    n_windows_completed: int = Field(ge=0)
    optimization_metric: str
    wfe: float | None = None
    wfe_passed: bool = False
    wfe_interpretation: str  # "strong" | "acceptable" | "weak" | "negative" | "indeterminate"
    wfe_threshold: float = Field(ge=0.0, le=10.0)
    overall_parameter_stability: float | None = None
    per_window_results: list[WindowResult]
    parameter_drift: dict[str, ParameterDrift]
    aggregate_oos_metrics: dict[str, float | None]
    oos_mean_metrics: dict[str, float | None]
    oos_std_metrics: dict[str, float | None]
    combined_oos_equity_curve: list[float] = Field(default_factory=list)
    sensitivity_result: SensitivityResult | None = None
    report_markdown: str | None = None
    persisted: bool = False
    data_start: str  # ISO 8601 UTC
    data_end: str  # ISO 8601 UTC
    started_at: str  # ISO 8601 UTC
    completed_at: str  # ISO 8601 UTC
    duration_seconds: float = Field(ge=0.0)

    @field_validator("wfe", "overall_parameter_stability", mode="before")
    @classmethod
    def _nan_to_none_scalar(cls, v: object) -> object:
        return _nan_to_none(v)

    @field_validator("aggregate_oos_metrics", "oos_mean_metrics", "oos_std_metrics", mode="before")
    @classmethod
    def _coerce_nested_nan(cls, v: object) -> object:
        if not isinstance(v, dict):
            return v
        return {
            k: (None if isinstance(val, float) and (math.isnan(val) or math.isinf(val)) else val)
            for k, val in v.items()
        }


# ═══════════════════════════════════════════════════════════════════════════════
# WalkForwardAnalyzer — orchestrator class
# ═══════════════════════════════════════════════════════════════════════════════

# ── Validation bounds (avoids PLR2004 magic-value warnings) ──────────────────
_WFE_THRESHOLD_MAX: float = 10.0
_WFE_THRESHOLD_WARN: float = 2.0
_DRIFT_COEFF_MEAN_EPSILON: float = 1e-10
_WFE_STRONG_THRESHOLD: float = 0.8
_RATIO_SUM_EPSILON: float = 1e-12
_MIN_CONSECUTIVE_VALUES: int = 2


class WalkForwardAnalyzer:
    """Walk-forward optimization orchestrator.

    Partitions data into sequential IS/OOS windows, optimizes parameters
    on each IS window via VectorbtAdapter, tests on OOS, computes WFE
    and parameter drift.  Follows the MonteCarloSimulator pattern:
    constructor DI, frozen result models, non-fatal persistence.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
        sensitivity_analyzer: SensitivityAnalyzer | None = None,
    ) -> None:
        """Initialize WalkForwardAnalyzer.

        Parameters
        ----------
        system_config:
            System configuration for backtest cost parameters.
        registry_db_path:
            Path to strategy_registry.sqlite. None → skip persistence.
        output_dir:
            Base directory for JSON export and report files.
            None → skip file export.
        sensitivity_analyzer:
            Pre-built SensitivityAnalyzer instance. Required if
            ``run_sensitivity=True``.
        """
        self._system_config = system_config
        self._registry_db_path = registry_db_path
        self._output_dir = output_dir
        self._sensitivity_analyzer = sensitivity_analyzer
        self._metrics_calculator = MetricsCalculator()

    # ── Input validation ─────────────────────────────────────────────────

    @staticmethod
    def _validate_inputs(  # noqa: PLR0912, PLR0913, PLR0915
        strategy_class: type,
        strategy_name: str,
        symbol: str,
        mode: str,
        optimization_metric: str,
        wfe_threshold: float,
        run_sensitivity: bool,
        sensitivity_analyzer: SensitivityAnalyzer | None,
        is_bars: int | None,
        oos_bars: int | None,
        n_windows: int | None,
        is_ratio: float | None,
        oos_ratio: float,
        start_date: object | None,
        end_date: object | None,
    ) -> None:
        """Validate all inputs before processing. Raises ``ValueError``."""
        # Strategy name pattern
        if not NAME_PATTERN.match(strategy_name) or len(strategy_name) > NAME_MAX_LENGTH:
            msg = f"Invalid strategy name '{strategy_name}'. Must match [a-z][a-z0-9_]* (max {NAME_MAX_LENGTH} chars)."
            raise ValueError(msg)

        # Symbol pattern
        if not _SYMBOL_PATTERN.match(symbol):
            msg = f"Invalid symbol '{symbol}'. Must match {SYMBOL_PATTERN.pattern}."
            raise ValueError(msg)

        # Mode validation
        if mode not in _VALID_MODES:
            msg = f"Invalid mode '{mode}'. Must be one of: {sorted(_VALID_MODES)}."
            raise ValueError(msg)

        # Optimization metric
        if optimization_metric not in METRIC_REGISTRY:
            msg = (
                f"Invalid optimization_metric '{optimization_metric}'. Valid options: {sorted(METRIC_REGISTRY.keys())}."
            )
            raise ValueError(msg)

        # WFE threshold range
        if not (0.0 <= wfe_threshold <= _WFE_THRESHOLD_MAX):
            msg = f"wfe_threshold {wfe_threshold} outside valid range [0.0, {_WFE_THRESHOLD_MAX}]."
            raise ValueError(msg)

        if wfe_threshold > _WFE_THRESHOLD_WARN:
            logger.warning(
                "wfe_threshold %.2f exceeds %.1f — this is unusually high "
                "and will most likely not lead to any passing results, as it "
                "requires OOS performance to exceed IS performance by that factor.",
                wfe_threshold,
                _WFE_THRESHOLD_WARN,
                extra=_DOMAIN,
            )

        # parameter_space attribute
        parameter_space = getattr(strategy_class, "parameter_space", None)
        if parameter_space is None or not isinstance(parameter_space, ParameterSpace):
            msg = (
                f"Strategy class '{strategy_class.__name__}' must have a "
                f"'parameter_space' attribute of type ParameterSpace."
            )
            raise ValueError(msg)

        # Non-empty parameters
        if not parameter_space.parameters:
            msg = (
                "Walk-forward analysis requires at least one optimizable "
                "parameter. The strategy's parameter_space.parameters dict "
                "is empty."
            )
            raise ValueError(msg)

        # Check for non-finite numeric parameters in any ParamRange
        for param_name, param_range in parameter_space.parameters.items():
            for val in param_range.generate_values():
                if math.isnan(val) or math.isinf(val):
                    msg = f"Non-finite value ({val}) in parameter '{param_name}' range. NaN/Inf not allowed."
                    raise ValueError(msg)

        # Sensitivity analyzer required
        if run_sensitivity and sensitivity_analyzer is None:
            msg = "Sensitivity analysis was requested (run_sensitivity=True) but no SensitivityAnalyzer was provided."
            raise ValueError(msg)

        # Partitioning mode detection
        mode_a = is_bars is not None or oos_bars is not None
        mode_b = n_windows is not None
        mode_c = is_ratio is not None

        active_count = sum([mode_a, mode_b, mode_c])
        if active_count > 1:
            conflicting = []
            if mode_a:
                conflicting.append("is_bars/oos_bars")
            if mode_b:
                conflicting.append("n_windows")
            if mode_c:
                conflicting.append("is_ratio")
            msg = f"Conflicting partitioning modes detected: {', '.join(conflicting)}. Only one mode may be specified."
            raise ValueError(msg)

        if active_count == 0:
            msg = "No partitioning mode specified. Provide one of: (a) is_bars + oos_bars, (b) n_windows, (c) is_ratio."
            raise ValueError(msg)

        # Mode (a) — both is_bars and oos_bars required
        if mode_a and (is_bars is None or oos_bars is None):
            missing = "oos_bars" if oos_bars is None else "is_bars"
            msg = f"Mode (a) requires both is_bars and oos_bars. Missing: {missing}."
            raise ValueError(msg)

        # oos_ratio validation for modes b and c
        if (mode_b or mode_c) and not (0.0 < oos_ratio < 1.0):
            msg = f"oos_ratio {oos_ratio} outside valid range (0.0, 1.0) exclusive."
            raise ValueError(msg)

        # start_date > end_date
        if start_date is not None and end_date is not None and start_date > end_date:
            msg = f"start_date ({start_date}) must not be after end_date ({end_date})."
            raise ValueError(msg)

    # ── Partitioning resolution ──────────────────────────────────────────

    @staticmethod
    def _resolve_partitioning(  # noqa: PLR0912
        total_bars: int,
        is_bars: int | None,
        oos_bars: int | None,
        n_windows: int | None,
        is_ratio: float | None,
        oos_ratio: float,
    ) -> tuple[int, int, int]:
        """Resolve partitioning mode and compute (is_bars, oos_bars, n_windows).

        Returns
        -------
        tuple[int, int, int]
            (is_bars, oos_bars, n_windows) — all concrete integers.

        Raises
        ------
        ValueError
            For conflicting modes, insufficient data, or minimum violations.
        """
        resolved_is: int
        resolved_oos: int
        resolved_n: int

        # Mode (a): fixed bar counts
        if is_bars is not None and oos_bars is not None:
            resolved_is = is_bars
            resolved_oos = oos_bars
            if resolved_is + resolved_oos > total_bars:
                msg = (
                    f"Insufficient data: is_bars ({resolved_is}) + "
                    f"oos_bars ({resolved_oos}) = {resolved_is + resolved_oos} "
                    f"exceeds total_bars ({total_bars}). Minimum data length: "
                    f"{resolved_is + resolved_oos}."
                )
                raise ValueError(msg)
            resolved_n = (total_bars - resolved_is) // resolved_oos

        # Mode (b): fixed window count
        elif n_windows is not None:
            if n_windows < _MIN_WINDOWS:
                msg = f"n_windows ({n_windows}) must be at least {_MIN_WINDOWS}."
                raise ValueError(msg)
            resolved_oos = int(total_bars / n_windows * oos_ratio)
            resolved_is = int(total_bars / n_windows * (1.0 - oos_ratio))
            resolved_n = n_windows

        # Mode (c): ratio-based
        elif is_ratio is not None:
            if is_ratio + oos_ratio > 1.0:
                msg = (
                    f"is_ratio ({is_ratio}) + oos_ratio ({oos_ratio}) = "
                    f"{is_ratio + oos_ratio:.4f} exceeds 1.0. "
                    f"Valid range: (0.0, 1.0]."
                )
                raise ValueError(msg)
            # Step i: estimate initial window count
            n_est = max(_MIN_WINDOWS, int(1.0 / oos_ratio))
            # Step ii: compute bar counts
            resolved_is = int(total_bars * is_ratio / n_est)
            resolved_oos = int(total_bars * oos_ratio / n_est)
            # Step ii continued: validate minimums before proceeding
            if resolved_is < _MIN_IS_BARS:
                msg = (
                    f"Computed IS bar count ({resolved_is}) is below "
                    f"minimum ({_MIN_IS_BARS}). Increase is_ratio or "
                    f"provide more data."
                )
                raise ValueError(msg)
            if resolved_oos < _MIN_OOS_BARS:
                msg = (
                    f"Computed OOS bar count ({resolved_oos}) is below "
                    f"minimum ({_MIN_OOS_BARS}). Increase oos_ratio or "
                    f"provide more data."
                )
                raise ValueError(msg)
            # Step iii: compute effective total
            if abs(is_ratio + oos_ratio - 1.0) < _RATIO_SUM_EPSILON:
                effective_total = total_bars
            else:
                effective_total = int(total_bars * (is_ratio + oos_ratio))
            # Step iv: compute actual window count
            resolved_n = (effective_total - resolved_is) // resolved_oos

        else:
            msg = "No partitioning mode specified. Provide one of: (a) is_bars + oos_bars, (b) n_windows, (c) is_ratio."
            raise ValueError(msg)

        # Post-computation validation
        if resolved_n < _MIN_WINDOWS:
            msg = (
                f"Computed window count ({resolved_n}) is below minimum "
                f"({_MIN_WINDOWS}). Total bars: {total_bars}, "
                f"is_bars: {resolved_is}, oos_bars: {resolved_oos}."
            )
            raise ValueError(msg)
        if resolved_is < _MIN_IS_BARS:
            msg = f"Computed IS bar count ({resolved_is}) is below minimum ({_MIN_IS_BARS})."
            raise ValueError(msg)
        if resolved_oos < _MIN_OOS_BARS:
            msg = f"Computed OOS bar count ({resolved_oos}) is below minimum ({_MIN_OOS_BARS})."
            raise ValueError(msg)

        return resolved_is, resolved_oos, resolved_n

    # ── Window bounds computation ────────────────────────────────────────

    @staticmethod
    def _build_window_bounds(
        step: int,
        is_bars: int,
        oos_bars: int,
        mode: str,
    ) -> tuple[int, int, int, int]:
        """Compute bar indices for one window step.

        Returns ``(is_start, is_end, oos_start, oos_end)`` as half-open
        intervals.
        """
        if mode == "rolling":
            is_start = step * oos_bars
            is_end = step * oos_bars + is_bars
        else:  # anchored
            is_start = 0
            is_end = is_bars + step * oos_bars
        oos_start = is_end
        oos_end = is_end + oos_bars
        return is_start, is_end, oos_start, oos_end

    # ── DataFrame → price dict conversion ────────────────────────────────

    @staticmethod
    def _df_to_price_dict(df: pd.DataFrame) -> dict[str, NDArray[np.float64]]:
        """Convert DataFrame slice to the dict format VectorbtAdapter expects.

        Extracts only OHLCV columns (ignores ``synthetic`` if present).
        Matches ``SweepEngine._df_to_price_dict()`` pattern exactly.
        """
        ohlcv_cols = ["open", "high", "low", "close", "volume"]
        return {col: df[col].values.astype(np.float64) for col in ohlcv_cols if col in df.columns}

    # ── Adapter construction ─────────────────────────────────────────────

    def _build_adapter(self, sec_type: str) -> VectorbtAdapter:
        """Construct VectorbtAdapter with costs from SystemConfig for given sec_type.

        Replicates ``SweepEngine``'s cost configuration logic exactly:
        selects the cost profile by sec_type, falls back to equities defaults.
        """
        mapping = {"STK": "equities", "FUT": "futures", "OPT": "options", "CASH": "fx"}
        cost_key = mapping.get(sec_type, "equities")

        backtest_cfg = self._system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get(cost_key, None)

        slippage_bps = float(backtest_cfg.default_slippage_bps)
        commission_rate = cost_cfg.rate if cost_cfg else 0.005
        commission_minimum = cost_cfg.minimum if cost_cfg else 1.0
        commission_maximum_pct = cost_cfg.maximum_pct if cost_cfg else 0.5

        return VectorbtAdapter(
            slippage_bps=slippage_bps,
            commission_rate=commission_rate,
            commission_minimum=commission_minimum,
            commission_maximum_pct=commission_maximum_pct,
            commission_model=cost_cfg.model if cost_cfg else "per_share",
        )

    # ── WFE computation ──────────────────────────────────────────────────

    @staticmethod
    def _compute_wfe(
        per_window_results: list[WindowResult],
        optimization_metric: str,
        wfe_threshold: float,
    ) -> tuple[float | None, bool, str]:
        """Compute WFE from completed window results.

        Returns ``(wfe_value, wfe_passed, wfe_interpretation)``.
        ``wfe_value`` is ``None`` when NaN.
        """
        polarity = METRIC_POLARITY.get(optimization_metric, "positive")

        # Collect IS/OOS values from completed windows only
        is_values: list[float] = []
        oos_values: list[float] = []
        for wr in per_window_results:
            if wr.status not in ("completed",):
                continue
            is_val = wr.is_metrics.get(optimization_metric)
            oos_val = wr.oos_metrics.get(optimization_metric)
            if is_val is not None and math.isfinite(is_val):
                is_values.append(is_val)
            if oos_val is not None and math.isfinite(oos_val):
                oos_values.append(oos_val)

        if not is_values or not oos_values:
            return None, False, "indeterminate"

        is_mean = sum(is_values) / len(is_values)
        oos_mean = sum(oos_values) / len(oos_values)

        # Guard against zero/nan/inf IS mean
        if is_mean == 0.0 or not math.isfinite(is_mean):
            logger.warning(
                "WFE computation: IS mean for '%s' is %s — cannot compute WFE.",
                optimization_metric,
                is_mean,
                extra=_DOMAIN,
            )
            return None, False, "indeterminate"

        wfe_raw = oos_mean / is_mean

        # For negative polarity metrics (lower is better), the WFE ratio is
        # inverted: if OOS duration is lower (better) than IS, WFE > 1.0.
        # The formula works as-is because lower/lower ratio correctly represents
        # performance transfer.  No polarity adjustment needed in the formula.
        _ = polarity  # consumed for documentation; formula is polarity-agnostic

        if not math.isfinite(wfe_raw):
            return None, False, "indeterminate"

        # Interpretation bands
        wfe_passed = wfe_raw >= wfe_threshold
        if wfe_raw >= _WFE_STRONG_THRESHOLD:
            interpretation = "strong"
        elif wfe_raw >= wfe_threshold:
            interpretation = "acceptable"
        elif wfe_raw >= 0.0:
            interpretation = "weak"
        else:
            interpretation = "negative"

        return wfe_raw, wfe_passed, interpretation

    # ── Parameter drift computation ──────────────────────────────────────

    @staticmethod
    def _compute_parameter_drift(
        per_window_results: list[WindowResult],
        param_names: list[str],
    ) -> tuple[dict[str, ParameterDrift], float | None]:
        """Compute per-parameter drift and overall stability.

        Returns ``(drift_dict, overall_parameter_stability)``.
        """
        drift_dict: dict[str, ParameterDrift] = {}
        finite_drift_coeffs: list[float] = []

        for pname in param_names:
            # Collect optimal values from completed windows
            values: list[float] = []
            for wr in per_window_results:
                if wr.status != "completed" or wr.optimal_params is None:
                    continue
                if pname in wr.optimal_params:
                    values.append(wr.optimal_params[pname])

            if not values:
                drift_dict[pname] = ParameterDrift(
                    param_name=pname,
                    values=[],
                    std_dev=float("nan"),
                    max_change=float("nan"),
                    drift_coefficient=float("nan"),
                )
                continue

            arr = np.array(values, dtype=np.float64)
            std_dev = float(np.std(arr, ddof=0))

            # max_change: max absolute diff between consecutive values
            if len(values) < _MIN_CONSECUTIVE_VALUES:
                max_change = 0.0
            else:
                diffs = np.abs(np.diff(arr))
                max_change = float(np.max(diffs))

            # drift_coefficient
            mean_val = float(np.mean(arr))
            drift_coeff = std_dev / abs(mean_val) if abs(mean_val) > _DRIFT_COEFF_MEAN_EPSILON else float("nan")

            drift_dict[pname] = ParameterDrift(
                param_name=pname,
                values=values,
                std_dev=std_dev,
                max_change=max_change,
                drift_coefficient=drift_coeff,
            )

            if math.isfinite(drift_coeff):
                finite_drift_coeffs.append(drift_coeff)

        # overall_parameter_stability
        if not finite_drift_coeffs:
            overall_stability: float | None = None
        else:
            clamped = [max(0.0, min(1.0, dc)) for dc in finite_drift_coeffs]
            overall_stability = 1.0 - (sum(clamped) / len(clamped))

        return drift_dict, overall_stability

    # ── Combined OOS equity curve ────────────────────────────────────────

    @staticmethod
    def _build_combined_oos_curve(
        per_window_results: list[WindowResult],
        oos_equity_curves: list[NDArray[np.float64]],
        oos_trade_pnls: list[NDArray[np.float64]],
    ) -> tuple[list[float], list[float]]:
        """Chain OOS equity curves multiplicatively.

        Returns ``(combined_equity_list, concatenated_trade_pnls)``.

        Parameters
        ----------
        per_window_results:
            Window result objects used to filter by status.
        oos_equity_curves:
            Parallel list of 1-D equity curve arrays (one per window).
            Empty arrays for non-completed windows.
        oos_trade_pnls:
            Parallel list of 1-D trade PnL arrays (one per window).
            Empty arrays for non-completed windows.
        """
        combined_equity: list[float] = []
        combined_pnls: list[float] = []
        prev_final: float | None = None

        for wr, eq_curve, pnls in zip(per_window_results, oos_equity_curves, oos_trade_pnls, strict=True):
            if wr.status != "completed" or len(eq_curve) == 0:
                continue

            # Concatenate trade PnLs
            if len(pnls) > 0:
                combined_pnls.extend(pnls.tolist())

            # Multiplicative chaining: scale so each window starts where
            # the previous ended
            if prev_final is None:
                # First completed window — unscaled
                combined_equity.extend(eq_curve.tolist())
            else:
                initial = float(eq_curve[0])
                scale = prev_final / initial if initial != 0.0 else 1.0
                combined_equity.extend((eq_curve * scale).tolist())

            if combined_equity:
                prev_final = combined_equity[-1]

        return combined_equity, combined_pnls

    # ── Per-window IS sweep ──────────────────────────────────────────────

    def _run_is_sweep(
        self,
        adapter: VectorbtAdapter,
        price_dict: dict[str, NDArray[np.float64]],
        param_grid: list[dict[str, float]],
        parameter_space: ParameterSpace,
        optimization_metric: str,
        bar_duration_minutes: float,
    ) -> tuple[dict[str, float] | None, dict[str, float]]:
        """Run IS sweep for one window. Returns ``(best_params, is_metrics)``.

        Calls ``adapter.execute_vectorized()`` with the full grid on the IS
        data, computes metrics for every combination via ``MetricsCalculator``,
        and selects the best by ``optimization_metric`` respecting
        ``METRIC_POLARITY``.

        Returns ``(None, {})`` if no combination produces a finite
        ``optimization_metric`` value.
        """
        equity_curves, trade_pnls_list, trade_records_list = adapter.execute_vectorized(
            price_dict,
            param_grid,
            parameter_space.indicators,
            parameter_space.entry_rule,
            parameter_space.exit_rule,
            short_entry_rule=parameter_space.short_entry_rule,
            short_exit_rule=parameter_space.short_exit_rule,
        )

        n_combos = equity_curves.shape[1]
        if n_combos == 0:
            return None, {}

        polarity = METRIC_POLARITY.get(optimization_metric, "positive")
        higher_is_better = polarity == "positive"

        best_idx: int | None = None
        best_value: float | None = None
        all_metrics: list[dict[str, float]] = []

        for col in range(n_combos):
            pnls = trade_pnls_list[col] if col < len(trade_pnls_list) else None
            records = trade_records_list[col] if col < len(trade_records_list) else None
            metrics = self._metrics_calculator.compute_all(
                equity_curves[:, col],
                pnls,
                records,
                bar_duration_minutes,
                close=price_dict.get("close"),
            )
            all_metrics.append(metrics)

            opt_val = metrics.get(optimization_metric)
            if opt_val is None or not math.isfinite(opt_val):
                continue

            if (
                best_idx is None
                or (higher_is_better and opt_val > best_value)
                or (not higher_is_better and opt_val < best_value)
            ):
                best_idx = col
                best_value = opt_val

        if best_idx is None:
            return None, {}

        return param_grid[best_idx], all_metrics[best_idx]

    # ── Per-window OOS test ──────────────────────────────────────────────

    def _run_oos_test(
        self,
        adapter: VectorbtAdapter,
        price_dict: dict[str, NDArray[np.float64]],
        best_params: dict[str, float],
        parameter_space: ParameterSpace,
        bar_duration_minutes: float,
    ) -> tuple[dict[str, float], NDArray[np.float64], NDArray[np.float64]]:
        """Run OOS backtest with fixed params.

        Returns ``(oos_metrics, equity_curve_1d, trade_pnls_1d)``.
        """
        single_grid = [best_params]
        equity_curves, trade_pnls_list, trade_records_list = adapter.execute_vectorized(
            price_dict,
            single_grid,
            parameter_space.indicators,
            parameter_space.entry_rule,
            parameter_space.exit_rule,
            short_entry_rule=parameter_space.short_entry_rule,
            short_exit_rule=parameter_space.short_exit_rule,
        )

        equity_1d = equity_curves[:, 0]
        pnls = trade_pnls_list[0] if trade_pnls_list else np.array([], dtype=np.float64)
        records = trade_records_list[0] if trade_records_list else None

        oos_metrics = self._metrics_calculator.compute_all(
            equity_1d,
            pnls,
            records,
            bar_duration_minutes,
            close=price_dict.get("close"),
        )

        return oos_metrics, equity_1d, pnls

    # ── Main orchestration loop ──────────────────────────────────────────

    def run(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        strategy_class: type,
        price_data: pd.DataFrame,
        symbol: str,
        bar_size: str,
        sec_type: str = "STK",
        *,
        mode: str = "rolling",
        is_bars: int | None = None,
        oos_bars: int | None = None,
        n_windows: int | None = None,
        is_ratio: float | None = None,
        oos_ratio: float = 0.30,
        optimization_metric: str = "sharpe",
        wfe_threshold: float = 0.5,
        max_grid_size: int = 10_000,
        run_sensitivity: bool = False,
        export_json: bool = False,
        generate_report: bool = True,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> WalkForwardResult:
        """Execute walk-forward analysis.

        Parameters
        ----------
        strategy_class:
            BaseStrategy subclass with a ``parameter_space`` attribute.
        price_data:
            OHLCV DataFrame with UTC DatetimeIndex.
        symbol:
            Trading symbol.
        bar_size:
            IBKR bar size string.
        sec_type:
            Security type: STK, FUT, OPT, CASH.
        mode:
            Window mode: ``"rolling"`` or ``"anchored"``.
        is_bars / oos_bars / n_windows / is_ratio / oos_ratio:
            Partitioning mode parameters. See ``_resolve_partitioning()``.
        optimization_metric:
            Metric for IS parameter selection.
        wfe_threshold:
            WFE pass/fail threshold.
        max_grid_size:
            Maximum parameter grid size.
        run_sensitivity:
            Enable post-WFA sensitivity pass.
        export_json:
            Write JSON result file.
        generate_report:
            Include Markdown report in result.
        start_date / end_date:
            Optional date filters on input data.

        Returns
        -------
        WalkForwardResult

        Raises
        ------
        ValueError
            For invalid inputs.
        WalkForwardError
            When all window steps fail.
        """
        started_at = datetime.now(UTC).isoformat()
        t0 = time.perf_counter()

        strategy_name: str = strategy_class.name  # type: ignore[attr-defined]

        self._validate_inputs(
            strategy_class=strategy_class,
            strategy_name=strategy_name,
            symbol=symbol,
            mode=mode,
            optimization_metric=optimization_metric,
            wfe_threshold=wfe_threshold,
            run_sensitivity=run_sensitivity,
            sensitivity_analyzer=self._sensitivity_analyzer,
            is_bars=is_bars,
            oos_bars=oos_bars,
            n_windows=n_windows,
            is_ratio=is_ratio,
            oos_ratio=oos_ratio,
            start_date=start_date,
            end_date=end_date,
        )

        # Apply date filtering
        df = price_data
        if start_date is not None:
            df = df[df.index >= start_date]  # type: ignore[operator]
        if end_date is not None:
            df = df[df.index <= end_date]  # type: ignore[operator]

        total_bars = len(df)
        if total_bars == 0:
            msg = "No data rows after date filtering."
            raise ValueError(msg)

        data_start = str(df.index[0])
        data_end = str(df.index[-1])

        # Resolve partitioning
        resolved_is, resolved_oos, resolved_n = self._resolve_partitioning(
            total_bars, is_bars, oos_bars, n_windows, is_ratio, oos_ratio
        )

        # Log trailing bars warning
        if mode == "rolling":
            trailing = (total_bars - resolved_is) % resolved_oos
        else:
            trailing = (total_bars - resolved_is) % resolved_oos
        if trailing > 0:
            logger.warning(
                "WFA: %d trailing bars unused after %d complete windows.",
                trailing,
                resolved_n,
                extra=_DOMAIN,
            )

        # Build param grid once
        parameter_space: ParameterSpace = strategy_class.parameter_space  # type: ignore[attr-defined]
        param_grid = build_param_grid(parameter_space, max_grid_size)

        # Build adapter once
        adapter = self._build_adapter(sec_type)

        # Compute bar duration
        bar_duration_minutes = BAR_SIZE_MINUTES.get(bar_size, 5.0)

        logger.info(
            "WFA starting: strategy=%s, symbol=%s, mode=%s, is=%d, oos=%d, windows=%d, metric=%s, grid_size=%d",
            strategy_name,
            symbol,
            mode,
            resolved_is,
            resolved_oos,
            resolved_n,
            optimization_metric,
            len(param_grid),
            extra=_DOMAIN,
        )

        # Main window loop
        per_window_results: list[WindowResult] = []
        oos_equity_curves: list[NDArray[np.float64]] = []
        oos_trade_pnls_arrays: list[NDArray[np.float64]] = []
        min_warmup_bars: int = getattr(strategy_class, "min_warmup_bars", 0)

        for step in range(resolved_n):
            is_start, is_end, oos_start, oos_end = self._build_window_bounds(step, resolved_is, resolved_oos, mode)

            logger.info(
                "WFA window %d/%d: IS[%d:%d] OOS[%d:%d]",
                step + 1,
                resolved_n,
                is_start,
                is_end,
                oos_start,
                oos_end,
                extra=_DOMAIN,
            )

            try:
                is_df = df.iloc[is_start:is_end]
                is_price_dict = self._df_to_price_dict(is_df)

                best_params, is_metrics = self._run_is_sweep(
                    adapter,
                    is_price_dict,
                    param_grid,
                    parameter_space,
                    optimization_metric,
                    bar_duration_minutes,
                )

                if best_params is None:
                    logger.warning(
                        "WFA window %d: no valid params (all NaN for '%s').",
                        step + 1,
                        optimization_metric,
                        extra=_DOMAIN,
                    )
                    per_window_results.append(
                        WindowResult(
                            window_index=step,
                            is_start=is_start,
                            is_end=is_end,
                            oos_start=oos_start,
                            oos_end=oos_end,
                            is_metrics=is_metrics,
                            status="no_valid_params",
                        )
                    )
                    oos_equity_curves.append(np.array([], dtype=np.float64))
                    oos_trade_pnls_arrays.append(np.array([], dtype=np.float64))
                    continue

                # Check OOS bars vs min_warmup_bars
                oos_bar_count = min(oos_end, total_bars) - oos_start
                if oos_bar_count < min_warmup_bars:
                    logger.warning(
                        "WFA window %d: OOS bars (%d) < min_warmup_bars (%d), skipping OOS.",
                        step + 1,
                        oos_bar_count,
                        min_warmup_bars,
                        extra=_DOMAIN,
                    )
                    per_window_results.append(
                        WindowResult(
                            window_index=step,
                            is_start=is_start,
                            is_end=is_end,
                            oos_start=oos_start,
                            oos_end=oos_end,
                            optimal_params=best_params,
                            is_metrics=is_metrics,
                            status="oos_too_short",
                        )
                    )
                    oos_equity_curves.append(np.array([], dtype=np.float64))
                    oos_trade_pnls_arrays.append(np.array([], dtype=np.float64))
                    continue

                # Run OOS test
                oos_df = df.iloc[oos_start : min(oos_end, total_bars)]
                oos_price_dict = self._df_to_price_dict(oos_df)
                oos_metrics, oos_equity, oos_pnls = self._run_oos_test(
                    adapter,
                    oos_price_dict,
                    best_params,
                    parameter_space,
                    bar_duration_minutes,
                )

                per_window_results.append(
                    WindowResult(
                        window_index=step,
                        is_start=is_start,
                        is_end=is_end,
                        oos_start=oos_start,
                        oos_end=oos_end,
                        optimal_params=best_params,
                        is_metrics=is_metrics,
                        oos_metrics=oos_metrics,
                        status="completed",
                    )
                )
                oos_equity_curves.append(oos_equity)
                oos_trade_pnls_arrays.append(oos_pnls)

                logger.info(
                    "WFA window %d completed: best_params=%s, OOS %s=%.4f",
                    step + 1,
                    best_params,
                    optimization_metric,
                    oos_metrics.get(optimization_metric, float("nan")),
                    extra=_DOMAIN,
                )

            except Exception as exc:
                logger.error(
                    "WFA window %d failed: %s",
                    step + 1,
                    exc,
                    exc_info=True,
                    extra=_DOMAIN,
                )
                per_window_results.append(
                    WindowResult(
                        window_index=step,
                        is_start=is_start,
                        is_end=is_end,
                        oos_start=oos_start,
                        oos_end=oos_end,
                        status="error",
                        error_message=str(exc),
                    )
                )
                oos_equity_curves.append(np.array([], dtype=np.float64))
                oos_trade_pnls_arrays.append(np.array([], dtype=np.float64))

        # Check for all-windows-failed
        completed_count = sum(1 for wr in per_window_results if wr.status == "completed")
        if completed_count == 0:
            errors_summary = "; ".join(
                f"window {wr.window_index}: {wr.status}" + (f" ({wr.error_message})" if wr.error_message else "")
                for wr in per_window_results
            )
            msg = f"All {len(per_window_results)} windows failed. Summary: {errors_summary}"
            raise WalkForwardError(msg)

        # Compute WFE
        wfe_val, wfe_passed, wfe_interp = self._compute_wfe(per_window_results, optimization_metric, wfe_threshold)

        # Compute parameter drift
        param_names = list(parameter_space.parameters.keys())
        drift_dict, overall_stability = self._compute_parameter_drift(per_window_results, param_names)

        # Build combined OOS curve
        combined_equity, combined_pnls = self._build_combined_oos_curve(
            per_window_results, oos_equity_curves, oos_trade_pnls_arrays
        )

        # Aggregate OOS metrics
        if completed_count >= _MIN_WINDOWS:
            combined_eq_arr = np.array(combined_equity, dtype=np.float64)
            combined_pnl_arr = np.array(combined_pnls, dtype=np.float64)
            aggregate_oos = self._metrics_calculator.compute_all(
                combined_eq_arr,
                combined_pnl_arr if len(combined_pnl_arr) > 0 else None,
                None,
                bar_duration_minutes,
            )
        else:
            logger.warning(
                "WFA produced fewer than %d completed windows (%d). Aggregate OOS metrics set to NaN.",
                _MIN_WINDOWS,
                completed_count,
                extra=_DOMAIN,
            )
            aggregate_oos = {k: float("nan") for k in METRIC_REGISTRY}

        # Per-metric mean and std across completed windows
        oos_metric_keys = set()
        for wr in per_window_results:
            if wr.status == "completed":
                oos_metric_keys.update(wr.oos_metrics.keys())

        oos_mean_metrics: dict[str, float | None] = {}
        oos_std_metrics: dict[str, float | None] = {}
        for key in sorted(oos_metric_keys):
            values = [
                wr.oos_metrics[key]
                for wr in per_window_results
                if wr.status == "completed"
                and key in wr.oos_metrics
                and wr.oos_metrics[key] is not None
                and math.isfinite(wr.oos_metrics[key])  # type: ignore[arg-type]
            ]
            if values:
                arr = np.array(values, dtype=np.float64)
                oos_mean_metrics[key] = float(np.mean(arr))
                oos_std_metrics[key] = float(np.std(arr, ddof=0))
            else:
                oos_mean_metrics[key] = float("nan")
                oos_std_metrics[key] = float("nan")

        # Optional sensitivity pass
        sensitivity_result: SensitivityResult | None = None
        if run_sensitivity and completed_count > 0:
            sensitivity_result = self._run_sensitivity_pass(
                strategy_class,
                strategy_name,
                symbol,
                bar_size,
                sec_type,
                optimization_metric,
                per_window_results,
            )

        # Build report
        wfa_id = f"wfa_{uuid.uuid4().hex[:12]}"
        completed_at = datetime.now(UTC).isoformat()
        duration_seconds = time.perf_counter() - t0

        report_markdown: str | None = None
        if generate_report:
            # Build a preliminary result for report generation
            prelim = WalkForwardResult(
                wfa_id=wfa_id,
                strategy_name=strategy_name,
                symbol=symbol,
                bar_size=bar_size,
                sec_type=sec_type,
                mode=mode,
                is_bars=resolved_is,
                oos_bars=resolved_oos,
                n_windows_completed=completed_count,
                optimization_metric=optimization_metric,
                wfe=wfe_val,
                wfe_passed=wfe_passed,
                wfe_interpretation=wfe_interp,
                wfe_threshold=wfe_threshold,
                overall_parameter_stability=overall_stability,
                per_window_results=per_window_results,
                parameter_drift=drift_dict,
                aggregate_oos_metrics=aggregate_oos,
                oos_mean_metrics=oos_mean_metrics,
                oos_std_metrics=oos_std_metrics,
                combined_oos_equity_curve=combined_equity,
                sensitivity_result=sensitivity_result,
                report_markdown=None,
                persisted=False,
                data_start=data_start,
                data_end=data_end,
                started_at=started_at,
                completed_at=completed_at,
                duration_seconds=duration_seconds,
            )
            report_markdown = self._generate_report(prelim)

        # Build final result
        result = WalkForwardResult(
            wfa_id=wfa_id,
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            mode=mode,
            is_bars=resolved_is,
            oos_bars=resolved_oos,
            n_windows_completed=completed_count,
            optimization_metric=optimization_metric,
            wfe=wfe_val,
            wfe_passed=wfe_passed,
            wfe_interpretation=wfe_interp,
            wfe_threshold=wfe_threshold,
            overall_parameter_stability=overall_stability,
            per_window_results=per_window_results,
            parameter_drift=drift_dict,
            aggregate_oos_metrics=aggregate_oos,
            oos_mean_metrics=oos_mean_metrics,
            oos_std_metrics=oos_std_metrics,
            combined_oos_equity_curve=combined_equity,
            sensitivity_result=sensitivity_result,
            report_markdown=report_markdown,
            persisted=False,
            data_start=data_start,
            data_end=data_end,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=duration_seconds,
        )

        # Persistence
        persisted = False
        if self._registry_db_path is not None:
            persisted = self._persist_result(result, max_grid_size=max_grid_size)

        # JSON export
        if export_json and self._output_dir is not None:
            self._export_json(result, symbol)
            if generate_report and report_markdown is not None:
                report_path = self._output_dir / "walk_forward" / strategy_name / symbol / f"{wfa_id}_report.md"
                try:
                    report_path.parent.mkdir(parents=True, exist_ok=True)
                    report_path.write_text(report_markdown, encoding="utf-8")
                except OSError:
                    logger.warning(
                        "Failed to write WFA report file at %s",
                        report_path,
                        exc_info=True,
                        extra=_DOMAIN,
                    )

        # Update persisted flag via model_copy
        if persisted:
            result = result.model_copy(update={"persisted": True})

        logger.info(
            "WFA completed: strategy=%s, symbol=%s, windows=%d/%d, WFE=%.4f (%s), persisted=%s, duration=%.1fs",
            strategy_name,
            symbol,
            completed_count,
            resolved_n,
            wfe_val if wfe_val is not None else float("nan"),
            wfe_interp,
            persisted,
            duration_seconds,
            extra=_DOMAIN,
        )

        return result

    # ── Sensitivity helper ───────────────────────────────────────────────

    def _run_sensitivity_pass(
        self,
        strategy_class: type,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
        optimization_metric: str,
        per_window_results: list[WindowResult],
    ) -> SensitivityResult | None:
        """Run optional post-WFA sensitivity analysis.

        Returns ``None`` on any failure (non-fatal).
        """
        completed = [wr for wr in per_window_results if wr.status == "completed" and wr.optimal_params is not None]
        if not completed:
            return None

        # Determine most-frequent parameter combination
        from collections import Counter

        param_tuples = [tuple(sorted(wr.optimal_params.items())) for wr in completed]  # type: ignore[union-attr]
        counts = Counter(param_tuples)
        max_freq = counts.most_common(1)[0][1]
        if max_freq > 1:
            # Pick the one that appeared in the latest window among tied candidates
            tied = {t for t, c in counts.items() if c == max_freq}
            for wr in reversed(completed):
                t = tuple(sorted(wr.optimal_params.items()))  # type: ignore[union-attr]
                if t in tied:
                    reference_params = dict(t)
                    break
            else:
                reference_params = dict(param_tuples[-1])
        else:
            # No repeats — use last completed window's params
            reference_params = dict(param_tuples[-1])

        _ = reference_params  # used by sensitivity analyzer via strategy_path

        # Resolve strategy source file
        try:
            strategy_path = Path(inspect.getfile(strategy_class))
        except TypeError:
            logger.warning(
                "Cannot determine source file for '%s' (dynamically defined class). Skipping sensitivity pass.",
                strategy_name,
                extra=_DOMAIN,
            )
            return None

        try:
            return self._sensitivity_analyzer.analyze(  # type: ignore[union-attr]
                strategy_name=strategy_name,
                symbol=symbol,
                bar_size=bar_size,
                sec_type=sec_type,
                metrics=[optimization_metric],
                rerun=True,
                strategy_path=strategy_path,
            )
        except Exception:
            logger.warning(
                "Sensitivity analysis failed for strategy '%s'. WFA result will not include sensitivity data.",
                strategy_name,
                exc_info=True,
                extra=_DOMAIN,
            )
            return None

    # ── Persistence ──────────────────────────────────────────────────────

    def _persist_result(self, result: WalkForwardResult, max_grid_size: int = 10_000) -> bool:
        """Persist to ``walk_forward_results`` table. Returns True on success."""
        if self._registry_db_path is None:
            return False

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.execute(
                "CREATE TABLE IF NOT EXISTS walk_forward_results ("
                "  wfa_id TEXT PRIMARY KEY,"
                "  strategy_name TEXT NOT NULL,"
                "  symbol TEXT NOT NULL,"
                "  bar_size TEXT NOT NULL,"
                "  sec_type TEXT NOT NULL,"
                "  mode TEXT NOT NULL,"
                "  is_bars INTEGER NOT NULL,"
                "  oos_bars INTEGER NOT NULL,"
                "  n_windows INTEGER NOT NULL,"
                "  optimization_metric TEXT NOT NULL,"
                "  wfe REAL,"
                "  wfe_passed INTEGER NOT NULL,"
                "  wfe_threshold REAL NOT NULL,"
                "  overall_parameter_stability REAL,"
                "  aggregate_oos_metrics_json TEXT NOT NULL,"
                "  per_window_detail_json TEXT NOT NULL,"
                "  parameter_drift_json TEXT NOT NULL,"
                "  sensitivity_result_json TEXT,"
                "  config_snapshot_json TEXT NOT NULL,"
                "  data_start TEXT NOT NULL,"
                "  data_end TEXT NOT NULL,"
                "  started_at TEXT NOT NULL,"
                "  completed_at TEXT NOT NULL,"
                "  duration_seconds REAL NOT NULL"
                ")"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_wfa_strategy ON walk_forward_results(strategy_name)")

            config_snapshot = {
                "slippage_bps": float(self._system_config.backtest.default_slippage_bps),
                "sec_type": result.sec_type,
                "optimization_metric": result.optimization_metric,
                "wfe_threshold": result.wfe_threshold,
                "mode": result.mode,
                "max_grid_size": max_grid_size,
            }
            cost_cfg = self._system_config.backtest.transaction_costs.get(
                {"STK": "equities", "FUT": "futures", "OPT": "options", "CASH": "fx"}.get(result.sec_type, "equities"),
                None,
            )
            if cost_cfg is not None:
                config_snapshot["commission_rate"] = cost_cfg.rate
                config_snapshot["commission_minimum"] = cost_cfg.minimum
                config_snapshot["commission_maximum_pct"] = cost_cfg.maximum_pct

            per_window_json = _nan_safe_json([wr.model_dump() for wr in result.per_window_results])
            drift_json = _nan_safe_json({k: v.model_dump() for k, v in result.parameter_drift.items()})
            sensitivity_json = (
                result.sensitivity_result.model_dump_json() if result.sensitivity_result is not None else None
            )

            with conn:
                conn.execute(
                    "INSERT INTO walk_forward_results ("
                    "  wfa_id, strategy_name, symbol, bar_size, sec_type, mode,"
                    "  is_bars, oos_bars, n_windows, optimization_metric,"
                    "  wfe, wfe_passed, wfe_threshold, overall_parameter_stability,"
                    "  aggregate_oos_metrics_json, per_window_detail_json,"
                    "  parameter_drift_json, sensitivity_result_json,"
                    "  config_snapshot_json, data_start, data_end,"
                    "  started_at, completed_at, duration_seconds"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        result.wfa_id,
                        result.strategy_name,
                        result.symbol,
                        result.bar_size,
                        result.sec_type,
                        result.mode,
                        result.is_bars,
                        result.oos_bars,
                        result.n_windows_completed,
                        result.optimization_metric,
                        result.wfe,
                        int(result.wfe_passed),
                        result.wfe_threshold,
                        result.overall_parameter_stability,
                        _nan_safe_json(result.aggregate_oos_metrics),
                        per_window_json,
                        drift_json,
                        sensitivity_json,
                        _nan_safe_json(config_snapshot),
                        result.data_start,
                        result.data_end,
                        result.started_at,
                        result.completed_at,
                        result.duration_seconds,
                    ),
                )
            return True
        except sqlite3.Error:
            logger.error(
                "Failed to persist WFA result for strategy %s",
                result.strategy_name,
                exc_info=True,
                extra=_DOMAIN,
            )
            return False
        finally:
            if conn is not None:
                conn.close()

    # ── JSON export ──────────────────────────────────────────────────────

    def _export_json(self, result: WalkForwardResult, symbol: str) -> None:
        """Write result as JSON file to ``output_dir``."""
        if self._output_dir is None:
            return
        try:
            out_path = self._output_dir / "walk_forward" / result.strategy_name / symbol / f"{result.wfa_id}.json"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(
                _nan_safe_json(result.model_dump()),
                encoding="utf-8",
            )
        except OSError:
            logger.warning(
                "Failed to export WFA JSON for %s/%s",
                result.strategy_name,
                symbol,
                exc_info=True,
                extra=_DOMAIN,
            )

    # ── Markdown report generation ───────────────────────────────────────

    @staticmethod
    def _generate_report(result: WalkForwardResult) -> str:  # noqa: PLR0915
        """Generate Markdown report string from WalkForwardResult."""
        _NA = "N/A"  # noqa: N806

        def _fmt(v: float | None) -> str:
            if v is None:
                return _NA
            if not math.isfinite(v):
                return _NA
            return f"{v:.4f}"

        def _truncate_params(params: dict[str, float] | None, max_len: int = 60) -> str:
            if params is None:
                return _NA
            s = json.dumps(params)
            if len(s) > max_len:
                return s[: max_len - 1] + "…"
            return s

        lines: list[str] = []

        # Summary header
        lines.append(f"# Walk-Forward Analysis: {result.strategy_name}")
        lines.append("")
        lines.append(f"- **Symbol**: {result.symbol}")
        lines.append(f"- **Bar Size**: {result.bar_size}")
        lines.append(f"- **Mode**: {result.mode}")
        lines.append(f"- **IS Bars**: {result.is_bars}")
        lines.append(f"- **OOS Bars**: {result.oos_bars}")
        lines.append(f"- **Windows Completed**: {result.n_windows_completed}")
        lines.append(f"- **Optimization Metric**: {result.optimization_metric}")
        lines.append(f"- **WFE**: {_fmt(result.wfe)} ({result.wfe_interpretation})")
        lines.append(f"- **WFE Passed**: {'Yes' if result.wfe_passed else 'No'} (threshold: {result.wfe_threshold})")
        lines.append(f"- **Parameter Stability**: {_fmt(result.overall_parameter_stability)}")
        lines.append(f"- **Data Range**: {result.data_start} to {result.data_end}")
        lines.append(f"- **Duration**: {result.duration_seconds:.1f}s")
        lines.append("")

        # Per-window table
        lines.append("## Per-Window Results")
        lines.append("")
        opt = result.optimization_metric
        lines.append(f"| Window | IS Bars | OOS Bars | Optimal Params | IS {opt} | OOS {opt} | Status |")
        lines.append("|--------|---------|----------|----------------|---------|---------|--------|")
        for wr in result.per_window_results:
            is_range = f"{wr.is_start}:{wr.is_end}"
            oos_range = f"{wr.oos_start}:{wr.oos_end}"
            params_str = _truncate_params(wr.optimal_params)
            is_metric = _fmt(wr.is_metrics.get(opt))
            oos_metric = _fmt(wr.oos_metrics.get(opt))
            lines.append(
                f"| {wr.window_index} | {is_range} | {oos_range} | {params_str} "
                f"| {is_metric} | {oos_metric} | {wr.status} |"
            )
        lines.append("")

        # Parameter drift table
        lines.append("## Parameter Drift")
        lines.append("")
        lines.append("| Parameter | Std Dev | Max Change | Drift Coefficient |")
        lines.append("|-----------|---------|------------|-------------------|")
        for pname, drift in result.parameter_drift.items():
            lines.append(
                f"| {pname} | {_fmt(drift.std_dev)} | {_fmt(drift.max_change)} | {_fmt(drift.drift_coefficient)} |"
            )
        lines.append("")

        # Aggregate OOS metrics
        lines.append("## Aggregate OOS Metrics")
        lines.append("")
        for key in sorted(result.aggregate_oos_metrics.keys()):
            val = result.aggregate_oos_metrics[key]
            lines.append(f"- **{key}**: {_fmt(val)}")
        lines.append("")

        # WFE interpretation
        lines.append("## WFE Interpretation")
        lines.append("")
        interp_map = {
            "strong": "WFE >= 0.8: IS-optimized parameters generalize well to OOS data.",
            "acceptable": f"WFE in [{result.wfe_threshold}, 0.8): Reasonable generalization.",
            "weak": f"WFE in [0.0, {result.wfe_threshold}): Poor generalization — possible overfitting.",
            "negative": "WFE < 0.0: OOS performance is opposite to IS — strong overfitting signal.",
            "indeterminate": "WFE could not be computed (insufficient data or NaN metrics).",
        }
        lines.append(interp_map.get(result.wfe_interpretation, "Unknown interpretation."))
        lines.append("")

        return "\n".join(lines)
