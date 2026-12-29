"""Parameter Sensitivity Analysis — Pydantic result models and orchestrator.

Provides frozen Pydantic models for sensitivity analysis outputs:
stability scores, cliff-edge warnings, parameter corridors, 1-D profiles,
and the root SensitivityResult container. All numeric fields that may be
non-computable use ``float | None`` with validators that reject NaN/Inf.

Layer 1 adds the ``SensitivityAnalyzer`` class with core NumPy computation
methods: CSV loading, stability scoring, cliff-edge detection, and corridor
identification. Layer 2 (orchestrator) and Layer 3 (CLI) follow in later tasks.

No imports from src/live/, src/dashboard/, or src/notifications/.
Vectorbt, plotly, and kaleido are NEVER imported at module level.
"""

from __future__ import annotations

import logging
import math
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, field_validator


if TYPE_CHECKING:
    from numpy.typing import NDArray

    from src.backtest.metrics import MetricsCalculator
    from src.backtest.vectorbt_screener import VectorbtAdapter
    from src.data.historical.parquet_store import ParquetStore

__all__: list[str] = [
    "CliffEdge",
    "ParameterCorridor",
    "ParameterProfile",
    "ProfileDataPoint",
    "SensitivityAnalyzer",
    "SensitivityResult",
    "StabilityScore",
]

logger = logging.getLogger(__name__)

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

# Minimum number of grid points required for valid sensitivity analysis
_MIN_GRID_ROWS: int = 3

# Minimum number of unique values on a parameter axis for gradient computation
_MIN_GRADIENT_POINTS: int = 2

# Minimum unique values for reliable gradient (below this, log a warning)
_RELIABLE_GRADIENT_POINTS: int = 3

# Minimum number of parameters for heatmap generation
_MIN_HEATMAP_PARAMS: int = 2

# Minimum neighborhood points for a valid stability score
_MIN_NEIGHBORHOOD_POINTS: int = 3


# ── Helper ────────────────────────────────────────────────────────────────────


def _is_nan_or_inf(value: object) -> bool:
    """Return True if value is a float that is NaN or infinite."""
    if not isinstance(value, float):
        return False
    return math.isnan(value) or math.isinf(value)


# ── Layer 0: Pydantic Data Models ─────────────────────────────────────────────


class StabilityScore(BaseModel):
    """Stability score for a single metric at the optimal parameter set.

    The score quantifies how flat the performance surface is around
    the optimal parameter combination. Higher values indicate a more
    robust optimum (less sensitive to parameter perturbation).

    Attributes
    ----------
    metric_name:
        Name of the analyzed metric (e.g. "sharpe", "max_drawdown").
    score:
        Stability value in [0.0, 1.0] or None if non-computable
        (insufficient neighborhood density or NaN metric at optimum).
    neighborhood_size:
        Number of grid points in the stability neighborhood.
    optimal_value:
        Metric value at the optimal parameter set, or None if NaN/Inf.
    """

    model_config = {"frozen": True}

    metric_name: str
    score: float | None = Field(default=None, ge=0.0, le=1.0)
    neighborhood_size: int = Field(ge=0)
    optimal_value: float | None = None

    @field_validator("score", "optimal_value", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float | None) -> float | None:
        """Convert NaN and infinity to None (non-computable sentinel)."""
        if v is None:
            return None
        if _is_nan_or_inf(v):
            return None
        return v


class CliffEdge(BaseModel):
    """A detected cliff-edge point on the parameter surface.

    Represents a grid point where a small parameter perturbation causes
    a disproportionate metric drop (gradient magnitude exceeds the
    configured threshold).

    Attributes
    ----------
    metric_name:
        Name of the analyzed metric.
    parameter_name:
        Parameter axis along which the cliff was detected.
    parameter_value:
        The parameter value at the cliff-edge point.
    gradient_magnitude:
        Absolute gradient magnitude at this point along the axis.
    metric_value:
        The metric value at this grid point.
    """

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    parameter_value: float
    gradient_magnitude: float
    metric_value: float

    @field_validator("gradient_magnitude", "metric_value", "parameter_value", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float) -> float:
        """Raise ValueError on NaN or infinity — cliff-edges must have finite values."""
        if _is_nan_or_inf(v):
            msg = f"NaN or infinity not allowed in CliffEdge fields: {v}"
            raise ValueError(msg)
        return v


class ParameterCorridor(BaseModel):
    """Contiguous range where a metric stays above the configured floor.

    Represents the "safe zone" for a single parameter: the range of
    values over which the target metric remains acceptable.

    Attributes
    ----------
    metric_name:
        Name of the analyzed metric.
    parameter_name:
        The parameter whose corridor is described.
    lower_bound:
        Grid value at the corridor start (inclusive).
    upper_bound:
        Grid value at the corridor end (inclusive).
    width:
        Corridor width in parameter units (upper_bound - lower_bound).
    """

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    lower_bound: float
    upper_bound: float
    width: float = Field(ge=0.0)

    @field_validator("lower_bound", "upper_bound", "width", mode="before")
    @classmethod
    def _reject_nan_inf(cls, v: float) -> float:
        """Raise ValueError on NaN or infinity — corridor bounds must be finite."""
        if _is_nan_or_inf(v):
            msg = f"NaN or infinity not allowed in ParameterCorridor fields: {v}"
            raise ValueError(msg)
        return v


class ProfileDataPoint(BaseModel):
    """Single point in a 1-D sensitivity profile.

    Attributes
    ----------
    parameter_value:
        The parameter value at this grid point.
    metric_value:
        The metric value at this grid point.
    is_cliff_edge:
        Whether this point was flagged as a cliff-edge.
    """

    model_config = {"frozen": True}

    parameter_value: float
    metric_value: float
    is_cliff_edge: bool = False


class ParameterProfile(BaseModel):
    """1-D sensitivity profile for a single parameter-metric pair.

    Contains the full slice of metric values along one parameter axis
    (with all other parameters held at their optimal values).

    Attributes
    ----------
    metric_name:
        Name of the analyzed metric.
    parameter_name:
        The parameter whose profile is described.
    data_points:
        Ordered list of (parameter_value, metric_value) pairs.
    """

    model_config = {"frozen": True}

    metric_name: str
    parameter_name: str
    data_points: list[ProfileDataPoint]


class SensitivityResult(BaseModel):
    """Root result model composing all sensitivity analysis outputs.

    Assembled at the end of ``SensitivityAnalyzer.analyze()`` to trigger
    Pydantic validation before writing JSON/Markdown. Downstream consumers
    (Feature 3.5 reporting, Feature 7.1 agent) parse this model from JSON.

    Attributes
    ----------
    strategy_name:
        Strategy identifier matching ``[a-z][a-z0-9_]*``.
    symbol:
        Trading symbol matching ``[A-Z0-9._]+``.
    bar_size:
        IBKR bar size string (e.g. "5 mins", "1 day").
    sec_type:
        Security type: STK, FUT, OPT, CASH.
    analyzed_metrics:
        List of metric names that were successfully analyzed.
    stability_scores:
        One StabilityScore per analyzed metric.
    cliff_edges:
        All detected cliff-edge points across all metrics.
    corridors:
        One ParameterCorridor per (metric, parameter) pair.
    heatmap_paths:
        Relative paths to generated heatmap PNG files.
    profiles:
        1-D sensitivity profiles per (metric, parameter) pair.
    profile_chart_paths:
        Relative paths to generated profile line chart PNGs.
    json_path:
        Absolute path to the written JSON results file, or None.
    markdown_path:
        Absolute path to the written Markdown report file, or None.
    """

    model_config = {"frozen": True}

    strategy_name: str
    symbol: str
    bar_size: str
    sec_type: str
    analyzed_metrics: list[str]
    stability_scores: list[StabilityScore]
    cliff_edges: list[CliffEdge]
    corridors: list[ParameterCorridor]
    heatmap_paths: list[str] = Field(default_factory=list)
    profiles: list[ParameterProfile] = Field(default_factory=list)
    profile_chart_paths: list[str] = Field(default_factory=list)
    json_path: str | None = None
    markdown_path: str | None = None


# ── Layer 1: SensitivityAnalyzer — Core Computation Methods ───────────────────


class SensitivityAnalyzer:
    """Orchestrates parameter sensitivity analysis for a strategy.

    Composes existing infrastructure — no new ABCs, no plugins.
    Constructor injection for all external dependencies.

    Layer 1 provides the core computation methods:
    - ``_load_grid_from_csv``: Load and validate full-grid CSV data
    - ``_compute_stability``: Compute stability score at optimal point
    - ``_detect_cliff_edges``: Detect high-gradient cliff-edge points
    - ``_compute_corridor``: Find contiguous corridor above metric floor

    Layer 2 adds the ``analyze()`` orchestrator entry point, re-run path,
    heatmap generation, and result serialization.
    """

    def __init__(
        self,
        vectorbt_adapter: VectorbtAdapter,
        metrics_calculator: MetricsCalculator,
        parquet_store: ParquetStore,
    ) -> None:
        self._vectorbt_adapter = vectorbt_adapter
        self._metrics_calculator = metrics_calculator
        self._parquet_store = parquet_store

    # ── Task 3.1: Load Grid from CSV ─────────────────────────────────────────

    def _load_grid_from_csv(
        self,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> tuple[pd.DataFrame, list[str], list[str]]:
        """Load full-grid CSV and separate parameter/metric columns.

        Reads the CSV produced by ``SweepEngine --verbose`` and splits columns
        into parameter columns (all columns before the first ``is_``-prefixed
        column) and metric columns (all ``is_``-prefixed columns).

        Parameters
        ----------
        strategy_name : str
            Strategy identifier.
        symbol : str
            Trading symbol.
        bar_size : str
            IBKR bar size string.
        sec_type : str
            Security type.

        Returns
        -------
        tuple[pd.DataFrame, list[str], list[str]]
            (validated_dataframe, param_column_names, metric_column_names)

        Raises
        ------
        FileNotFoundError
            If CSV not found at expected path.
        ValueError
            If CSV structure is invalid or insufficient data remains.
        """
        csv_path = (
            Path("research") / "optimized_params" / f"{strategy_name}_{sec_type}" / bar_size / f"{symbol}_full_grid.csv"
        )

        if not csv_path.exists():
            msg = (
                f"Full-grid CSV not found at: {csv_path}\n"
                f"Run `research.py sweep --strategy {strategy_name} --symbols {symbol} "
                f'--bar-size "{bar_size}" --sec-type {sec_type} --verbose` to generate it.'
            )
            raise FileNotFoundError(msg)

        df = pd.read_csv(csv_path)

        # Split columns: everything before first is_* prefix = param cols
        all_columns = list(df.columns)
        param_columns: list[str] = []
        metric_columns: list[str] = []

        found_first_metric = False
        for col in all_columns:
            if col.startswith("is_"):
                found_first_metric = True
                metric_columns.append(col)
            elif not found_first_metric:
                param_columns.append(col)
            else:
                # Column after first is_ that doesn't start with is_ — treat as metric
                # (shouldn't happen with well-formed CSVs, but be defensive)
                metric_columns.append(col)

        if len(param_columns) < 1:
            msg = (
                f"CSV at {csv_path} has {len(param_columns)} parameter column(s) "
                f"(expected at least 1). Columns found: {all_columns}"
            )
            raise ValueError(msg)

        if len(metric_columns) == 0:
            msg = (
                f"CSV at {csv_path} has 0 metric columns (expected at least 1 "
                f"with 'is_' prefix). Columns found: {all_columns}"
            )
            raise ValueError(msg)

        # Exclude rows with NaN/empty/non-numeric in metric columns
        original_row_count = len(df)
        df_metrics_numeric = df[metric_columns].apply(pd.to_numeric, errors="coerce")
        valid_mask = df_metrics_numeric.notna().all(axis=1)
        df_valid = df[valid_mask].copy()
        excluded_count = original_row_count - len(df_valid)

        if excluded_count > 0:
            logger.warning(
                "Excluded %d of %d rows with NaN/empty/non-numeric metric values from %s",
                excluded_count,
                original_row_count,
                csv_path,
                extra=_DOMAIN,
            )
            # Overwrite metric columns with the coerced numeric values for valid rows
            df_valid[metric_columns] = df_metrics_numeric[valid_mask]

        if len(df_valid) < _MIN_GRID_ROWS:
            msg = (
                f"Insufficient data for sensitivity analysis: only {len(df_valid)} valid "
                f"row(s) remain after excluding {excluded_count} invalid rows from "
                f"{original_row_count} total in {csv_path}. Minimum required: {_MIN_GRID_ROWS}."
            )
            raise ValueError(msg)

        # Ensure metric columns are float64 in the output DataFrame
        for col in metric_columns:
            df_valid[col] = pd.to_numeric(df_valid[col], errors="coerce")

        # Reset index for clean array extraction downstream
        df_valid = df_valid.reset_index(drop=True)

        return df_valid, param_columns, metric_columns

    # ── Task 3.2: Compute Stability Score ─────────────────────────────────────

    def _compute_stability(
        self,
        grid_values: NDArray[np.float64],
        param_arrays: dict[str, NDArray[np.float64]],
        optimal_idx: int,
        metric_name: str,
        neighborhood_pct: int,
    ) -> StabilityScore:
        """Compute stability score for a single metric at the optimal point.

        The stability score quantifies how flat the performance surface is
        around the optimal parameter combination. A score of 1.0 means
        zero variance (perfectly flat); 0.0 means the neighborhood standard
        deviation equals or exceeds the optimal metric value.

        Parameters
        ----------
        grid_values : NDArray[np.float64]
            1-D array of metric values for all grid points.
        param_arrays : dict[str, NDArray[np.float64]]
            Parameter name → 1-D array of values for each grid point.
        optimal_idx : int
            Index of the optimal point in the grid arrays.
        metric_name : str
            Name of the metric being analyzed.
        neighborhood_pct : int
            Percentage (1-50) defining the +/- neighborhood around optimal.

        Returns
        -------
        StabilityScore
            Validated score model with score in [0, 1] or None.
        """
        metric_at_optimum = float(grid_values[optimal_idx])

        # If the metric at the optimum is NaN, report non-computable
        if math.isnan(metric_at_optimum) or math.isinf(metric_at_optimum):
            logger.warning(
                "Metric '%s' is NaN/Inf at optimal parameters — stability non-computable",
                metric_name,
                extra=_DOMAIN,
            )
            return StabilityScore(
                metric_name=metric_name,
                score=None,
                neighborhood_size=0,
                optimal_value=None,
            )

        # Build neighborhood mask: all grid points within +/-neighborhood_pct% of optimal
        mask = np.ones(len(grid_values), dtype=np.bool_)
        for param_arr in param_arrays.values():
            optimal_val = float(param_arr[optimal_idx])

            if optimal_val == 0.0:
                # Use ±1 grid step (adjacent unique values) for zero-valued params
                unique_vals = np.sort(np.unique(param_arr))
                idx_in_unique = int(np.searchsorted(unique_vals, optimal_val))
                lo = float(unique_vals[max(0, idx_in_unique - 1)])
                hi = float(unique_vals[min(len(unique_vals) - 1, idx_in_unique + 1)])
            else:
                lo = optimal_val * (1.0 - neighborhood_pct / 100.0)
                hi = optimal_val * (1.0 + neighborhood_pct / 100.0)

            # Ensure lo <= hi (handles negative optimal values)
            if lo > hi:
                lo, hi = hi, lo

            mask &= (param_arr >= lo) & (param_arr <= hi)

        neighborhood_values = grid_values[mask]
        neighborhood_size = len(neighborhood_values)

        if neighborhood_size < _MIN_NEIGHBORHOOD_POINTS:
            logger.warning(
                "Metric '%s': neighborhood has only %d point(s) (minimum 3 required) — stability non-computable",
                metric_name,
                neighborhood_size,
                extra=_DOMAIN,
            )
            return StabilityScore(
                metric_name=metric_name,
                score=None,
                neighborhood_size=neighborhood_size,
                optimal_value=metric_at_optimum,
            )

        # Compute stability: 1 - (std / |optimal|), clamped to [0, 1]
        epsilon = 1e-8
        std_neighborhood = float(np.std(neighborhood_values, ddof=0))
        score = max(0.0, min(1.0, 1.0 - (std_neighborhood / max(epsilon, abs(metric_at_optimum)))))

        return StabilityScore(
            metric_name=metric_name,
            score=score,
            neighborhood_size=neighborhood_size,
            optimal_value=metric_at_optimum,
        )

    # ── Task 3.3: Detect Cliff-Edges ─────────────────────────────────────────

    def _detect_cliff_edges(
        self,
        grid_values: NDArray[np.float64],
        param_arrays: dict[str, NDArray[np.float64]],
        metric_name: str,
        cliff_threshold: float,
    ) -> list[CliffEdge]:
        """Detect cliff-edges via np.gradient along each parameter axis.

        For each parameter, extracts the 1-D slice of metric values along
        that axis (with other parameters held at their optimal values),
        computes the numerical gradient, and flags all points where the
        absolute gradient exceeds ``cliff_threshold``.

        Parameters
        ----------
        grid_values : NDArray[np.float64]
            1-D array of metric values for all grid points.
        param_arrays : dict[str, NDArray[np.float64]]
            Parameter name → 1-D array of values for each grid point.
        metric_name : str
            Name of the metric being analyzed.
        cliff_threshold : float
            Minimum absolute gradient magnitude to flag as a cliff-edge.

        Returns
        -------
        list[CliffEdge]
            All detected cliff-edge points (may be empty).
        """
        # Determine optimal index (highest metric value, first occurrence)
        optimal_idx = int(np.argmax(grid_values))
        param_names = list(param_arrays.keys())

        cliff_edges: list[CliffEdge] = []

        for param_name in param_names:
            param_arr = param_arrays[param_name]

            # Build 1-D slice: filter rows where ALL other params match optimal
            slice_mask = np.ones(len(grid_values), dtype=np.bool_)
            for other_name in param_names:
                if other_name != param_name:
                    slice_mask &= param_arrays[other_name] == param_arrays[other_name][optimal_idx]

            slice_param_vals = param_arr[slice_mask]
            slice_metric_vals = grid_values[slice_mask]

            # Sort by parameter value for correct gradient computation
            sort_idx = np.argsort(slice_param_vals)
            sorted_params = slice_param_vals[sort_idx]
            sorted_metrics = slice_metric_vals[sort_idx]

            unique_count = len(np.unique(sorted_params))
            if unique_count < _MIN_GRADIENT_POINTS:
                continue

            if unique_count < _RELIABLE_GRADIENT_POINTS:
                logger.warning(
                    "Parameter '%s' has only %d unique grid points — gradient may be unreliable",
                    param_name,
                    unique_count,
                    extra=_DOMAIN,
                )

            # Compute gradient with actual parameter spacing
            gradient = np.gradient(sorted_metrics, sorted_params)

            # Flag points where |gradient| exceeds threshold
            cliff_mask = np.abs(gradient) > cliff_threshold
            for idx in np.where(cliff_mask)[0]:
                grad_mag = float(np.abs(gradient[idx]))
                # Skip if gradient magnitude is NaN/Inf (degenerate spacing)
                if math.isnan(grad_mag) or math.isinf(grad_mag):
                    continue
                cliff_edges.append(
                    CliffEdge(
                        metric_name=metric_name,
                        parameter_name=param_name,
                        parameter_value=float(sorted_params[idx]),
                        gradient_magnitude=grad_mag,
                        metric_value=float(sorted_metrics[idx]),
                    )
                )

        return cliff_edges

    # ── Task 3.4: Compute Corridor ───────────────────────────────────────────

    def _compute_corridor(
        self,
        grid_values: NDArray[np.float64],
        param_arrays: dict[str, NDArray[np.float64]],
        optimal_idx: int,
        metric_name: str,
        corridor_floor: float,
    ) -> list[ParameterCorridor]:
        """Compute parameter corridors for a single metric.

        For each parameter, takes the 1-D slice along that axis (other
        params at optimal) and finds the longest contiguous run containing
        the optimal point where the metric stays at or above the floor.

        Parameters
        ----------
        grid_values : NDArray[np.float64]
            1-D array of metric values for all grid points.
        param_arrays : dict[str, NDArray[np.float64]]
            Parameter name → 1-D array of values for each grid point.
        optimal_idx : int
            Index of the optimal point in the grid arrays.
        metric_name : str
            Name of the metric being analyzed.
        corridor_floor : float
            Minimum metric value for corridor membership.

        Returns
        -------
        list[ParameterCorridor]
            One corridor per parameter.
        """
        param_names = list(param_arrays.keys())
        corridors: list[ParameterCorridor] = []

        for param_name in param_names:
            param_arr = param_arrays[param_name]
            optimal_param_val = float(param_arr[optimal_idx])

            # Filter to 1-D slice: rows where all OTHER params match optimal
            slice_mask = np.ones(len(grid_values), dtype=np.bool_)
            for other_name in param_names:
                if other_name != param_name:
                    slice_mask &= param_arrays[other_name] == param_arrays[other_name][optimal_idx]

            slice_param_vals = param_arr[slice_mask]
            slice_metric_vals = grid_values[slice_mask]

            # Sort by parameter value
            sort_idx = np.argsort(slice_param_vals)
            sorted_params = slice_param_vals[sort_idx]
            sorted_metrics = slice_metric_vals[sort_idx]

            # Find optimal index in the sorted slice
            # Use the closest match to handle floating-point comparison
            opt_idx_in_slice = int(np.argmin(np.abs(sorted_params - optimal_param_val)))

            # Check if optimal point itself meets the floor
            if sorted_metrics[opt_idx_in_slice] < corridor_floor:
                corridors.append(
                    ParameterCorridor(
                        metric_name=metric_name,
                        parameter_name=param_name,
                        lower_bound=optimal_param_val,
                        upper_bound=optimal_param_val,
                        width=0.0,
                    )
                )
                continue

            # Expand outward from optimal while metric >= corridor_floor
            lo_idx = opt_idx_in_slice
            hi_idx = opt_idx_in_slice

            while lo_idx > 0 and sorted_metrics[lo_idx - 1] >= corridor_floor:
                lo_idx -= 1

            while hi_idx < len(sorted_metrics) - 1 and sorted_metrics[hi_idx + 1] >= corridor_floor:
                hi_idx += 1

            lo_bound = float(sorted_params[lo_idx])
            hi_bound = float(sorted_params[hi_idx])
            width = hi_bound - lo_bound

            corridors.append(
                ParameterCorridor(
                    metric_name=metric_name,
                    parameter_name=param_name,
                    lower_bound=lo_bound,
                    upper_bound=hi_bound,
                    width=width,
                )
            )

        return corridors

    # ── Layer 2: Orchestrator Entry Point ─────────────────────────────────────

    def analyze(  # noqa: PLR0913
        self,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
        metrics: list[str],
        neighborhood_pct: int = 10,
        cliff_threshold: float = 0.5,
        corridor_floor: float = 1.0,
        rerun: bool = False,
        strategy_path: Path | None = None,
        heatmaps: bool | None = None,
    ) -> SensitivityResult:
        """Run full sensitivity analysis. Main entry point.

        Parameters
        ----------
        strategy_name : str
            Strategy identifier matching ``[a-z][a-z0-9_]*``.
        symbol : str
            Trading symbol matching ``[A-Z0-9._]+``.
        bar_size : str
            IBKR bar size string (must be in VALID_BAR_SIZES).
        sec_type : str
            Security type: STK, FUT, OPT, CASH.
        metrics : list[str]
            Metric names to analyze (must map to ``is_{metric}`` columns).
        neighborhood_pct : int
            Percentage for stability neighborhood (1-50).
        cliff_threshold : float
            Gradient magnitude threshold for cliff detection (>0.0).
        corridor_floor : float
            Minimum metric value for corridor identification.
        rerun : bool
            If True, re-runs the grid via VectorbtAdapter instead of CSV.
        strategy_path : Path | None
            Path to strategy file (required for re-run path).
        heatmaps : bool | None
            Whether to generate 2-D heatmaps. None = auto (True for 2+ params,
            False for 1-parameter strategies).

        Returns
        -------
        SensitivityResult
            Validated result model containing all analysis outputs.

        Raises
        ------
        FileNotFoundError
            If CSV not found and rerun=False.
        ValueError
            If grid data is insufficient or all metrics are invalid.
        """
        # Load or re-run grid data
        if rerun and strategy_path is not None:
            df, param_columns, metric_columns = self._rerun_grid(strategy_path, symbol, bar_size, sec_type)
        else:
            df, param_columns, metric_columns = self._load_grid_from_csv(strategy_name, symbol, bar_size, sec_type)

        # Validate requested metrics against available columns
        available_metric_names = [col.removeprefix("is_") for col in metric_columns]
        valid_metrics: list[str] = []
        for m in metrics:
            if m in available_metric_names:
                valid_metrics.append(m)
            else:
                logger.warning(
                    "Metric '%s' not found in grid columns. Available: %s",
                    m,
                    available_metric_names,
                    extra=_DOMAIN,
                )

        if not valid_metrics:
            msg = f"No valid metrics to analyze. Requested: {metrics}. Available columns: {available_metric_names}"
            raise ValueError(msg)

        # Determine optimal index: row with highest value of primary metric
        primary_metric_col = f"is_{valid_metrics[0]}"
        primary_values = df[primary_metric_col].to_numpy(dtype=np.float64)
        optimal_idx = int(np.argmax(primary_values))

        # Extract param arrays for computation
        param_arrays: dict[str, NDArray[np.float64]] = {
            col: df[col].to_numpy(dtype=np.float64) for col in param_columns
        }
        optimal_params: dict[str, float] = {col: float(param_arrays[col][optimal_idx]) for col in param_columns}

        # Resolve heatmaps flag
        if heatmaps is None:
            heatmaps = len(param_columns) >= _MIN_HEATMAP_PARAMS

        # Per-metric analysis
        all_stability_scores: list[StabilityScore] = []
        all_cliff_edges: list[CliffEdge] = []
        all_corridors: list[ParameterCorridor] = []

        for metric_name in valid_metrics:
            metric_col = f"is_{metric_name}"
            metric_values = df[metric_col].to_numpy(dtype=np.float64)

            stability = self._compute_stability(metric_values, param_arrays, optimal_idx, metric_name, neighborhood_pct)
            all_stability_scores.append(stability)

            cliffs = self._detect_cliff_edges(metric_values, param_arrays, metric_name, cliff_threshold)
            all_cliff_edges.extend(cliffs)

            corridors = self._compute_corridor(metric_values, param_arrays, optimal_idx, metric_name, corridor_floor)
            all_corridors.extend(corridors)

        # Output directory
        output_dir = Path("research") / "sensitivity" / strategy_name / sec_type / bar_size / symbol

        # Generate 1-D profiles (PRIMARY — always produced)
        profile_chart_paths, profiles = self._generate_1d_profiles(
            df, param_columns, metric_columns, optimal_params, all_cliff_edges, output_dir
        )

        # Generate 2-D heatmaps (optional)
        heatmap_paths = self._generate_heatmaps(
            df, param_columns, metric_columns, optimal_params, output_dir, heatmaps=heatmaps
        )

        # Assemble result (triggers Pydantic validation)
        result = SensitivityResult(
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            analyzed_metrics=valid_metrics,
            stability_scores=all_stability_scores,
            cliff_edges=all_cliff_edges,
            corridors=all_corridors,
            heatmap_paths=heatmap_paths,
            profiles=profiles,
            profile_chart_paths=profile_chart_paths,
        )

        # Write results to disk
        self._write_results(result, output_dir)

        return result

    # ── Task 6.2: Re-Run Grid ────────────────────────────────────────────────

    def _rerun_grid(  # noqa: PLR0912, PLR0915
        self,
        strategy_path: Path,
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> tuple[pd.DataFrame, list[str], list[str]]:
        """Re-run sweep grid via VectorbtAdapter and MetricsCalculator.

        Dynamically imports the strategy module, builds the full parameter
        grid from its ``parameter_space`` attribute, runs vectorized
        simulation, computes metrics, and constructs a DataFrame matching
        the CSV schema.

        Parameters
        ----------
        strategy_path : Path
            Filesystem path to the strategy .py file.
        symbol : str
            Trading symbol.
        bar_size : str
            IBKR bar size string.
        sec_type : str
            Security type.

        Returns
        -------
        tuple[pd.DataFrame, list[str], list[str]]
            Same format as ``_load_grid_from_csv``.

        Raises
        ------
        ValueError
            If strategy cannot be loaded or lacks parameter_space,
            or if ParquetStore has no data for the symbol.
        """
        import importlib.util

        from src.backtest.parameter_sweep import ParameterSpace, build_param_grid

        # Load strategy module dynamically
        spec = importlib.util.spec_from_file_location("_dynamic_strategy", str(strategy_path))
        if spec is None or spec.loader is None:
            msg = f"Cannot load strategy from path: {strategy_path}"
            raise ValueError(msg)

        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        # Find parameter_space attribute
        parameter_space: ParameterSpace | None = None
        for attr_name in dir(module):
            attr = getattr(module, attr_name)
            if isinstance(attr, type) and hasattr(attr, "parameter_space"):
                # Found a strategy class with parameter_space
                instance = attr.__new__(attr)  # type: ignore[call-overload]
                parameter_space = getattr(instance, "parameter_space", None)
                break
            if isinstance(attr, ParameterSpace):
                parameter_space = attr
                break

        if parameter_space is None:
            msg = (
                f"Strategy at {strategy_path} does not expose a 'parameter_space' "
                f"attribute (must be a ParameterSpace instance or a class with one)."
            )
            raise ValueError(msg)

        # Load price data from ParquetStore
        try:
            price_df = self._parquet_store.read(symbol=symbol, sec_type=sec_type, bar_size=bar_size)
        except Exception as exc:
            msg = (
                f"No data available in ParquetStore for symbol={symbol}, "
                f"bar_size={bar_size}, sec_type={sec_type}: {exc}"
            )
            raise ValueError(msg) from exc

        if price_df is None or price_df.empty:
            msg = f"ParquetStore returned empty data for symbol={symbol}, bar_size={bar_size}, sec_type={sec_type}"
            raise ValueError(msg)

        # Build parameter grid
        param_grid = build_param_grid(parameter_space, max_grid_size=100_000)
        if not param_grid:
            msg = "Parameter grid is empty — no combinations to evaluate"
            raise ValueError(msg)

        # Prepare price data for VectorbtAdapter
        price_data: dict[str, NDArray[np.float64]] = {
            "open": price_df["open"].to_numpy(dtype=np.float64),
            "high": price_df["high"].to_numpy(dtype=np.float64),
            "low": price_df["low"].to_numpy(dtype=np.float64),
            "close": price_df["close"].to_numpy(dtype=np.float64),
            "volume": price_df["volume"].to_numpy(dtype=np.float64),
        }

        # Run vectorized simulation
        try:
            equity_curves, trade_pnls_list, trade_records_list = self._vectorbt_adapter.execute_vectorized(
                price_data=price_data,
                param_grid=param_grid,
                indicators=parameter_space.indicators,
                entry_rule=parameter_space.entry_rule,
                exit_rule=parameter_space.exit_rule,
                short_entry_rule=parameter_space.short_entry_rule,
                short_exit_rule=parameter_space.short_exit_rule,
            )
        except Exception as exc:
            msg = f"VectorbtAdapter execution failed for strategy at {strategy_path}: {exc}"
            raise ValueError(msg) from exc

        # Compute metrics for each combination
        from src.backtest.metrics import METRIC_REGISTRY

        metric_names = list(METRIC_REGISTRY.keys())
        all_metrics: list[dict[str, float]] = []

        # Determine bar duration for metrics (approximate from bar_size)
        bar_duration_hours = _bar_size_to_hours(bar_size)

        for i in range(len(param_grid)):
            eq_curve = equity_curves[:, i] if i < equity_curves.shape[1] else np.array([])
            trade_pnls = trade_pnls_list[i] if i < len(trade_pnls_list) else np.array([])
            trade_records = trade_records_list[i] if i < len(trade_records_list) else np.array([])

            metrics_dict = self._metrics_calculator.compute_all(eq_curve, trade_pnls, trade_records, bar_duration_hours)
            all_metrics.append(metrics_dict)

        # Construct DataFrame matching CSV schema
        param_names = list(param_grid[0].keys())

        rows: list[dict[str, float]] = []
        for i, params in enumerate(param_grid):
            row: dict[str, float] = {}
            for pname in param_names:
                row[pname] = params[pname]
            if i < len(all_metrics):
                for m in metric_names:
                    val = all_metrics[i].get(m, float("nan"))
                    row[f"is_{m}"] = val if val is not None else float("nan")
            rows.append(row)

        df = pd.DataFrame(rows)
        param_columns = param_names
        metric_columns = [col for col in df.columns if col.startswith("is_")]

        # Write grid CSV for future fast-path use
        output_dir = Path("research") / "sensitivity" / strategy_path.stem / sec_type / bar_size
        output_dir.mkdir(parents=True, exist_ok=True)
        csv_path = output_dir / f"{symbol}_full_grid.csv"
        df.to_csv(csv_path, index=False)
        logger.info(
            "Re-run grid written to %s (%d combinations)",
            csv_path,
            len(param_grid),
            extra=_DOMAIN,
        )

        # Apply same validation as CSV path
        original_row_count = len(df)
        df_metrics_numeric = df[metric_columns].apply(pd.to_numeric, errors="coerce")
        valid_mask = df_metrics_numeric.notna().all(axis=1)
        df_valid = df[valid_mask].copy()
        excluded_count = original_row_count - len(df_valid)

        if excluded_count > 0:
            logger.warning(
                "Excluded %d of %d rows with NaN metrics from re-run grid",
                excluded_count,
                original_row_count,
                extra=_DOMAIN,
            )
            df_valid[metric_columns] = df_metrics_numeric[valid_mask]

        if len(df_valid) < _MIN_GRID_ROWS:
            msg = (
                f"Insufficient data from re-run: only {len(df_valid)} valid row(s) "
                f"from {original_row_count} total. Minimum required: {_MIN_GRID_ROWS}."
            )
            raise ValueError(msg)

        for col in metric_columns:
            df_valid[col] = pd.to_numeric(df_valid[col], errors="coerce")

        df_valid = df_valid.reset_index(drop=True)
        return df_valid, param_columns, metric_columns

    # ── Task 6.2b: Generate 1-D Profiles ─────────────────────────────────────

    def _generate_1d_profiles(
        self,
        df: pd.DataFrame,
        param_columns: list[str],
        metric_columns: list[str],
        optimal_params: dict[str, float],
        cliff_edges: list[CliffEdge],
        output_dir: Path,
    ) -> tuple[list[str], list[ParameterProfile]]:
        """Generate 1-D sensitivity profile line charts and data tables.

        For each metric x parameter combination, produces a line chart showing
        metric value vs parameter value (holding other params at optimal).
        Also produces structured data tables with cliff-edge annotations.

        This is the PRIMARY analysis output — produced for ALL strategies
        regardless of parameter count.

        Parameters
        ----------
        df : pd.DataFrame
            Validated grid DataFrame with param and metric columns.
        param_columns : list[str]
            Parameter column names.
        metric_columns : list[str]
            Metric column names (``is_``-prefixed).
        optimal_params : dict[str, float]
            Optimal parameter values (used for slice filtering).
        cliff_edges : list[CliffEdge]
            Previously detected cliff-edges (for annotation).
        output_dir : Path
            Directory for PNG output files.

        Returns
        -------
        tuple[list[str], list[ParameterProfile]]
            (list of relative PNG file paths, list of ParameterProfile instances)
        """
        chart_paths: list[str] = []
        profiles: list[ParameterProfile] = []

        # Build cliff-edge lookup: (metric_name, param_name, param_value) -> True
        cliff_lookup: set[tuple[str, str, float]] = set()
        for edge in cliff_edges:
            cliff_lookup.add((edge.metric_name, edge.parameter_name, edge.parameter_value))

        for metric_col in metric_columns:
            metric_name = metric_col.removeprefix("is_")

            for param_name in param_columns:
                # Filter to 1-D slice: other params at optimal
                slice_mask = pd.Series(True, index=df.index)
                for other_param in param_columns:
                    if other_param != param_name:
                        slice_mask &= df[other_param] == optimal_params[other_param]

                subset = df[slice_mask].copy()
                if subset.empty:
                    continue

                # Sort by parameter value
                subset = subset.sort_values(param_name).reset_index(drop=True)
                param_values = subset[param_name].to_numpy(dtype=np.float64)
                metric_values = subset[metric_col].to_numpy(dtype=np.float64)

                # Build ProfileDataPoint list with cliff-edge annotation
                data_points: list[ProfileDataPoint] = []
                for i in range(len(param_values)):
                    pval = float(param_values[i])
                    mval = float(metric_values[i])
                    is_cliff = (metric_name, param_name, pval) in cliff_lookup
                    data_points.append(
                        ProfileDataPoint(
                            parameter_value=pval,
                            metric_value=mval,
                            is_cliff_edge=is_cliff,
                        )
                    )

                profiles.append(
                    ParameterProfile(
                        metric_name=metric_name,
                        parameter_name=param_name,
                        data_points=data_points,
                    )
                )

                # Render line chart via plotly (deferred import)
                filename = f"profile_{metric_name}_{param_name}.png"
                try:
                    import plotly.graph_objects as go  # type: ignore[import-untyped]

                    fig = go.Figure(
                        data=go.Scatter(
                            x=param_values.tolist(),
                            y=metric_values.tolist(),
                            mode="lines+markers",
                            name=metric_name,
                        )
                    )
                    fig.update_layout(
                        title=f"{metric_name}: {param_name} sensitivity",
                        xaxis_title=param_name,
                        yaxis_title=metric_name,
                    )

                    output_dir.mkdir(parents=True, exist_ok=True)
                    filepath = output_dir / filename
                    fig.write_image(str(filepath), width=800, height=500)
                    chart_paths.append(filename)
                except Exception as exc:
                    logger.warning(
                        "Failed to render profile chart %s: %s",
                        filename,
                        exc,
                        extra=_DOMAIN,
                    )
                    # Data table still produced — only PNG skipped

        return chart_paths, profiles

    # ── Task 6.3: Generate Heatmaps ──────────────────────────────────────────

    def _generate_heatmaps(
        self,
        df: pd.DataFrame,
        param_columns: list[str],
        metric_columns: list[str],
        optimal_params: dict[str, float],
        output_dir: Path,
        heatmaps: bool = True,
    ) -> list[str]:
        """Generate 2-D heatmap PNGs for parameter pairs.

        For 2-parameter strategies: single heatmap per metric using full grid.
        For 3+ parameter strategies: C(n,2) pairwise heatmaps per metric,
        filtering to rows where unplotted parameters equal optimal values.

        Parameters
        ----------
        df : pd.DataFrame
            Validated grid DataFrame.
        param_columns : list[str]
            Parameter column names.
        metric_columns : list[str]
            Metric column names (``is_``-prefixed).
        optimal_params : dict[str, float]
            Optimal parameter values for slice filtering.
        output_dir : Path
            Directory for PNG output files.
        heatmaps : bool
            If False, return empty list immediately.

        Returns
        -------
        list[str]
            Relative filenames of successfully written heatmap PNGs.
        """
        if not heatmaps:
            return []

        if len(param_columns) < _MIN_HEATMAP_PARAMS:
            return []

        from itertools import combinations

        heatmap_paths: list[str] = []
        pairs = list(combinations(param_columns, 2))

        for metric_col in metric_columns:
            metric_name = metric_col.removeprefix("is_")

            for param_x, param_y in pairs:
                # Filter: unplotted params at optimal
                mask = pd.Series(True, index=df.index)
                for p in param_columns:
                    if p not in (param_x, param_y):
                        mask &= df[p] == optimal_params[p]
                subset = df[mask]

                if subset[param_x].nunique() < _MIN_HEATMAP_PARAMS:
                    logger.warning(
                        "Heatmap skipped for %s: %s has fewer than %d unique values",
                        metric_name,
                        param_x,
                        _MIN_HEATMAP_PARAMS,
                        extra=_DOMAIN,
                    )
                    continue

                if subset[param_y].nunique() < _MIN_HEATMAP_PARAMS:
                    logger.warning(
                        "Heatmap skipped for %s: %s has fewer than %d unique values",
                        metric_name,
                        param_y,
                        _MIN_HEATMAP_PARAMS,
                        extra=_DOMAIN,
                    )
                    continue

                # Pivot to 2-D matrix
                pivot = subset.pivot_table(index=param_y, columns=param_x, values=metric_col, aggfunc="first")

                filename = f"heatmap_{metric_name}_{param_x}_vs_{param_y}.png"
                try:
                    import plotly.graph_objects as go

                    fig = go.Figure(
                        data=go.Heatmap(
                            z=pivot.values,
                            x=[str(v) for v in pivot.columns.tolist()],
                            y=[str(v) for v in pivot.index.tolist()],
                            colorscale="RdYlGn",
                            colorbar={"title": metric_name},
                        )
                    )
                    fig.update_layout(
                        title=f"{metric_name}: {param_x} vs {param_y}",
                        xaxis_title=param_x,
                        yaxis_title=param_y,
                    )

                    output_dir.mkdir(parents=True, exist_ok=True)
                    filepath = output_dir / filename
                    fig.write_image(str(filepath), width=800, height=600)
                    heatmap_paths.append(filename)
                except Exception as exc:
                    logger.warning(
                        "Failed to render heatmap %s: %s",
                        filename,
                        exc,
                        extra=_DOMAIN,
                    )
                    # Continue with remaining heatmaps

        return heatmap_paths

    # ── Task 6.4: Write Results & Markdown Report ─────────────────────────────

    def _write_results(
        self,
        result: SensitivityResult,
        output_dir: Path,
    ) -> None:
        """Write JSON and Markdown outputs to disk.

        Creates the output directory if it doesn't exist, serializes the
        SensitivityResult to JSON, and generates a portable CommonMark
        sub-report.

        Parameters
        ----------
        result : SensitivityResult
            Validated result model to persist.
        output_dir : Path
            Target directory for output files.

        Raises
        ------
        OSError
            If directory creation or file writing fails.
        """
        try:
            output_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            msg = f"Cannot create output directory {output_dir}: {exc}"
            raise OSError(msg) from exc

        # Write JSON
        json_path = output_dir / "sensitivity_results.json"
        try:
            json_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
        except OSError as exc:
            msg = f"Cannot write JSON results to {json_path}: {exc}"
            raise OSError(msg) from exc

        # Write Markdown
        markdown_path = output_dir / "sensitivity_report.md"
        markdown_content = self._generate_markdown_report(result)
        try:
            markdown_path.write_text(markdown_content, encoding="utf-8")
        except OSError as exc:
            msg = f"Cannot write Markdown report to {markdown_path}: {exc}"
            raise OSError(msg) from exc

        logger.info(
            "Sensitivity results written to %s (JSON + Markdown)",
            output_dir,
            extra=_DOMAIN,
        )

    def _generate_markdown_report(
        self,
        result: SensitivityResult,
    ) -> str:
        """Render the portable CommonMark sub-report string.

        Uses H3 (``###``) headings only so the report can be embedded as an
        appendix section in a parent report without heading conflicts.

        Standard CommonMark only — no HTML tags, no CSS, no JavaScript,
        no base64 content.

        Parameters
        ----------
        result : SensitivityResult
            Validated result model to render.

        Returns
        -------
        str
            Complete Markdown report content.
        """
        lines: list[str] = []

        lines.append(f"### Parameter Sensitivity Analysis: {result.strategy_name}")
        lines.append("")
        lines.append(f"**Symbol**: {result.symbol} | **Bar Size**: {result.bar_size} | **Sec Type**: {result.sec_type}")
        lines.append("")

        # ── Stability Score Summary Table
        lines.append("### Stability Scores")
        lines.append("")
        lines.append("| Metric | Score | Neighborhood Size | Optimal Value |")
        lines.append("|--------|-------|-------------------|---------------|")
        for ss in result.stability_scores:
            score_str = f"{ss.score:.4f}" if ss.score is not None else "N/A"
            opt_str = f"{ss.optimal_value:.4f}" if ss.optimal_value is not None else "N/A"
            lines.append(f"| {ss.metric_name} | {score_str} | {ss.neighborhood_size} | {opt_str} |")
        lines.append("")

        # ── Cliff-Edge Warnings Table
        lines.append("### Cliff-Edge Warnings")
        lines.append("")
        if result.cliff_edges:
            lines.append("| Metric | Parameter | Value | Gradient | Metric Value |")
            lines.append("|--------|-----------|-------|----------|--------------|")
            lines.extend(
                f"| {ce.metric_name} | {ce.parameter_name} | "
                f"{ce.parameter_value:.4f} | {ce.gradient_magnitude:.4f} | "
                f"{ce.metric_value:.4f} |"
                for ce in result.cliff_edges
            )
        else:
            lines.append("No cliff-edges detected.")
        lines.append("")

        # ── Corridor Width Table
        lines.append("### Parameter Corridors")
        lines.append("")
        if result.corridors:
            lines.append("| Metric | Parameter | Lower Bound | Upper Bound | Width |")
            lines.append("|--------|-----------|-------------|-------------|-------|")
            lines.extend(
                f"| {c.metric_name} | {c.parameter_name} | {c.lower_bound:.4f} | {c.upper_bound:.4f} | {c.width:.4f} |"
                for c in result.corridors
            )
        else:
            lines.append("No corridors computed.")
        lines.append("")

        # ── Profile Charts
        if result.profile_chart_paths:
            lines.append("### Sensitivity Profiles")
            lines.append("")
            lines.extend(f"![Profile](./{path})" for path in result.profile_chart_paths)
            lines.append("")

        # ── Heatmap Images
        if result.heatmap_paths:
            lines.append("### Heatmaps")
            lines.append("")
            lines.extend(f"![Heatmap](./{path})" for path in result.heatmap_paths)
            lines.append("")
        elif not result.heatmap_paths and len(result.analyzed_metrics) > 0:
            lines.append("### Heatmaps")
            lines.append("")
            lines.append("Heatmap images unavailable (headless renderer not installed).")
            lines.append("")

        return "\n".join(lines)


# ── Module-level helper ───────────────────────────────────────────────────────


def _bar_size_to_hours(bar_size: str) -> float:
    """Convert an IBKR bar size string to approximate duration in hours.

    Used for annualization in MetricsCalculator during re-run path.
    """
    mapping: dict[str, float] = {
        "1 min": 1.0 / 60.0,
        "5 mins": 5.0 / 60.0,
        "15 mins": 15.0 / 60.0,
        "30 mins": 30.0 / 60.0,
        "1 hour": 1.0,
        "4 hours": 4.0,
        "1 day": 6.5,  # RTH trading hours
    }
    return mapping.get(bar_size, 1.0)
