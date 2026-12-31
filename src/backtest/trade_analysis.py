"""MAE/MFE trade analysis for stop-loss and take-profit calibration.

Computes Maximum Adverse Excursion (MAE) and Maximum Favorable Excursion (MFE)
for historical trade records.  Generates scatter and distribution plots for
position-sizing calibration.  Persists structured results to JSON and SQLite.

Feature 9.5 — purely additive research module, invoked exclusively from
``research.py trade-analysis``.  No live-path interaction.
"""

import csv
import logging
import math
import sqlite3
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Self

import numpy as np
import pandas as pd
from numpy.typing import NDArray
from pydantic import BaseModel, Field, model_validator

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.core.const import BAR_PERIOD_SECONDS, VALID_BAR_SIZES
from src.core.errors import TradeAnalysisError
from src.indicators.adapter import DataFrameAdapter
from src.indicators.core import (
    adx,
    atr,
    bollinger_bands,
    ema,
    macd,
    obv,
    rsi,
    sma,
    stochastic,
    vwap,
)


__all__: list[str] = [
    "AggregateStats",
    "EntryFactorConfig",
    "ExcursionRecord",
    "TradeAnalysisResult",
    "TradeAnalyzer",
    "TradeRecord",
    "adapt_from_adhoc",
    "adapt_from_csv",
    "adapt_from_numpy",
    "adapt_from_zipline",
]

logger: logging.Logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Module-level constants
# ---------------------------------------------------------------------------

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}
"""Logging extra dict for all log calls in this module."""

_CSV_MAX_SIZE_BYTES: int = 100 * 1024 * 1024
"""Maximum CSV file size in bytes (100 MB safety limit)."""

_CSV_REQUIRED_COLUMNS: frozenset[str] = frozenset(
    {
        "entry_bar",
        "exit_bar",
        "entry_price",
        "exit_price",
        "pnl",
        "quantity",
        "side",
    }
)
"""Required column names in CSV trade record files."""

_VALID_VALUE_MODES: frozenset[str] = frozenset({"dollar", "percent_entry", "percent_position"})
"""Accepted value mode strings for excursion display units."""

_MIN_TRADES_FOR_CHARTS: int = 2
"""Minimum qualifying trades required for chart generation (Req 6.8, 7.5)."""

_MIN_POINTS_FOR_REGRESSION: int = 2
"""Minimum data points required for linear regression overlay (Req 6.4)."""

_REGRESSION_STD_FLOOR: float = 1e-12
"""Minimum standard deviation required for regression; below this the data is
considered constant and regression is skipped to avoid LAPACK DLASCLS warnings."""

_MODE_MAE_ATTR: dict[str, str] = {
    "dollar": "mae_dollar",
    "percent_entry": "mae_pct_entry",
    "percent_position": "mae_pct_position",
}
"""ExcursionRecord attribute for MAE in the selected value mode."""

_MODE_MFE_ATTR: dict[str, str] = {
    "dollar": "mfe_dollar",
    "percent_entry": "mfe_pct_entry",
    "percent_position": "mfe_pct_position",
}
"""ExcursionRecord attribute for MFE in the selected value mode."""


# ---------------------------------------------------------------------------
# Pydantic models
# ---------------------------------------------------------------------------


class TradeRecord(BaseModel):
    """Validated trade record for MAE/MFE analysis input.

    Represents a single completed round-trip trade with entry/exit bar indices
    into a price DataFrame, direction, PnL, and optional position sizing.

    Reqs: 1.1-1.7
    """

    model_config = {"frozen": True, "strict": True}

    entry_bar: int = Field(ge=0)
    exit_bar: int = Field(ge=0)
    entry_price: float = Field(gt=0)
    exit_price: float = Field(gt=0)
    side: Literal["LONG", "SHORT"]
    pnl: float
    quantity: float = Field(gt=0)
    position_size: float | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _validate_bar_ordering(self) -> Self:
        """Entry bar must not come after exit bar (Req 1.2). A trade may start and end on one bar."""
        if self.entry_bar > self.exit_bar:
            msg = f"entry_bar ({self.entry_bar}) must not be after exit_bar ({self.exit_bar})"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_finiteness(self) -> Self:
        """All numeric fields must be finite -- rejects NaN and Inf (Req 1.3)."""
        for field_name in ("entry_price", "exit_price", "pnl", "quantity"):
            value: float = getattr(self, field_name)
            if not math.isfinite(value):
                msg = f"{field_name} must be finite, got {value}"
                raise ValueError(msg)
        if self.position_size is not None and not math.isfinite(self.position_size):
            msg = f"position_size must be finite, got {self.position_size}"
            raise ValueError(msg)
        return self


class EntryFactorConfig(BaseModel):
    """Configuration for indicator-based entry-factor tagging.

    Specifies which technical indicator to evaluate at each trade's entry bar
    and which output to select for multi-output indicators (e.g. MACD line
    vs. signal line vs. histogram).

    Reqs: 5.1-5.4, 8.1
    """

    model_config = {"frozen": True, "strict": True}

    indicator_name: str
    params: dict[str, int | float] = Field(default_factory=dict)
    output_index: int = Field(default=0, ge=0)


class ExcursionRecord(BaseModel):
    """Computed MAE/MFE excursion for a single trade.

    Carries the original trade fields plus all computed excursion metrics
    in every value mode.  Produced by ``TradeAnalyzer._compute_excursions()``.

    Reqs: 3.1-3.8, 5.1-5.4, 9.1
    """

    model_config = {"frozen": True}

    entry_bar: int
    exit_bar: int
    entry_price: float
    exit_price: float
    side: str
    pnl: float
    quantity: float
    duration_bars: int
    mae_price: float
    mfe_price: float
    mae_dollar: float
    mfe_dollar: float
    mae_pct_entry: float
    mfe_pct_entry: float
    mae_pct_position: float
    mfe_pct_position: float
    entry_factor_value: float | None = None


class AggregateStats(BaseModel):
    """Descriptive statistics for an excursion value array.

    All fields default to ``None`` when the input array is empty or
    contains only non-finite values.

    Req 9.1
    """

    model_config = {"frozen": True}

    mean: float | None = None
    median: float | None = None
    std: float | None = None
    pct_10: float | None = None
    pct_25: float | None = None
    pct_75: float | None = None
    pct_90: float | None = None


class TradeAnalysisResult(BaseModel):
    """Complete result of a single MAE/MFE analysis run.

    Returned by ``TradeAnalyzer.analyze()`` and persisted to JSON + SQLite.

    Reqs: 9.1-9.4
    """

    model_config = {"frozen": True}

    run_id: str
    strategy_name: str
    symbol: str
    bar_size: str
    price_bar_size: str | None = None
    value_mode: str
    analysis_start: str
    analysis_end: str
    total_trade_count: int
    qualifying_trade_count: int
    skipped_trade_count: int
    excursion_records: list[ExcursionRecord]
    mae_stats: AggregateStats
    mfe_stats: AggregateStats
    optimal_stop_distance: float | None = None
    optimal_target_distance: float | None = None
    chart_files: list[str] = Field(default_factory=list)
    entry_factor_config: EntryFactorConfig | None = None
    created_at: str
    computation_seconds: float


# ---------------------------------------------------------------------------
# Indicator dispatch table
# ---------------------------------------------------------------------------

INDICATOR_DISPATCH: dict[str, tuple[Callable[..., Any], list[str], bool, int]] = {
    "sma": (sma, ["close"], False, 1),
    "ema": (ema, ["close"], False, 1),
    "rsi": (rsi, ["close"], False, 1),
    "macd": (macd, ["close"], True, 3),
    "bollinger_bands": (bollinger_bands, ["close"], True, 3),
    "atr": (atr, ["high", "low", "close"], False, 1),
    "adx": (adx, ["high", "low", "close"], False, 1),
    "stochastic": (stochastic, ["high", "low", "close"], True, 2),
    "vwap": (vwap, ["close", "volume"], False, 1),
    "obv": (obv, ["close", "volume"], False, 1),
}
"""Static indicator dispatch table for entry-factor computation.

Each entry maps an indicator name to a 4-tuple of:

- **function**: the indicator function from ``src.indicators.core``
- **input_columns**: DataFrame column names to extract via ``DataFrameAdapter``
- **is_multi_output**: ``True`` if the function returns a tuple of arrays
- **num_outputs**: number of output arrays (1 for single-output, 2+ for multi)

Resolution via ``eval()``/``exec()``/``compile()`` is prohibited per
``tech_constraints.md`` S3 -- all references are direct function objects.

Reqs: 8.1, 8.5, 8.7
"""


# ---------------------------------------------------------------------------
# TradeAnalyzer — core computation engine
# ---------------------------------------------------------------------------


class TradeAnalyzer:
    """MAE/MFE trade analysis engine.

    Constructor-injected orchestrator following the ``MonteCarloSimulator``
    pattern: ``registry_db_path`` and ``output_dir`` are optional -- pass
    ``None`` to skip persistence or chart generation.

    Reqs: 9.2, 9.3, 12.1
    """

    def __init__(
        self,
        registry_db_path: Path | None = None,
        output_dir: Path | None = None,
    ) -> None:
        self._registry_db_path: Path | None = registry_db_path
        self._output_dir: Path | None = output_dir

    # -- 6.2: vectorized excursion computation ----------------------------

    @staticmethod
    def _compute_excursion_for_trade(
        trade: TradeRecord,
        high_slice: NDArray[np.float64],
        low_slice: NDArray[np.float64],
    ) -> ExcursionRecord:
        """Compute MAE/MFE excursion metrics for a single trade.

        Shared helper used by both ``_compute_excursions()`` (base resolution)
        and ``_compute_finer_excursions()`` (fine resolution).  Callers are
        responsible for NaN-checking the slices and providing the correct
        high/low arrays for the trade's holding period.

        Reqs: 3.1-3.8, 5.1-5.4
        """
        pos_size: float = trade.position_size if trade.position_size is not None else trade.entry_price * trade.quantity
        entry_p: np.float64 = np.float64(trade.entry_price)

        if trade.side == "LONG":
            mae_price: float = max(0.0, float(entry_p - np.nanmin(low_slice)))
            mfe_price: float = max(0.0, float(np.nanmax(high_slice) - entry_p))
        else:  # SHORT
            mae_price = max(0.0, float(np.nanmax(high_slice) - entry_p))
            mfe_price = max(0.0, float(entry_p - np.nanmin(low_slice)))

        mae_dollar: float = max(0.0, mae_price * trade.quantity)
        mfe_dollar: float = max(0.0, mfe_price * trade.quantity)
        mae_pct_entry: float = max(0.0, (mae_price / trade.entry_price) * 100.0)
        mfe_pct_entry: float = max(0.0, (mfe_price / trade.entry_price) * 100.0)

        if pos_size > 0.0:
            mae_pct_position: float = max(0.0, (mae_dollar / pos_size) * 100.0)
            mfe_pct_position: float = max(0.0, (mfe_dollar / pos_size) * 100.0)
        else:
            mae_pct_position = 0.0
            mfe_pct_position = 0.0

        return ExcursionRecord(
            entry_bar=trade.entry_bar,
            exit_bar=trade.exit_bar,
            entry_price=trade.entry_price,
            exit_price=trade.exit_price,
            side=trade.side,
            pnl=trade.pnl,
            quantity=trade.quantity,
            duration_bars=trade.exit_bar - trade.entry_bar,
            mae_price=mae_price,
            mfe_price=mfe_price,
            mae_dollar=mae_dollar,
            mfe_dollar=mfe_dollar,
            mae_pct_entry=mae_pct_entry,
            mfe_pct_entry=mfe_pct_entry,
            mae_pct_position=mae_pct_position,
            mfe_pct_position=mfe_pct_position,
        )

    @staticmethod
    def _compute_excursions(
        trades: list[TradeRecord],
        high: NDArray[np.float64],
        low: NDArray[np.float64],
        n_bars: int,
    ) -> list[ExcursionRecord | None]:
        """Compute MAE/MFE for each trade against high/low price arrays.

        Returns a list parallel to *trades* where each element is either an
        ``ExcursionRecord`` with all value-mode metrics or ``None`` if the
        trade was skipped (out-of-bounds or all-NaN holding period).

        Uses ``np.nanmin`` / ``np.nanmax`` for tolerant NaN handling (D-3).
        All computation uses ``numpy.float64`` per ``tech_constraints.md`` S1.

        Reqs: 1.4, 3.1-3.8, 5.1-5.4, NFR-1, NFR-2
        """
        results: list[ExcursionRecord | None] = []

        for trade in trades:
            # Skip out-of-bounds trades (Req 3.7)
            if trade.entry_bar >= n_bars or trade.exit_bar >= n_bars:
                logger.warning(
                    "Trade bar indices out of bounds: entry_bar=%d, exit_bar=%d, n_bars=%d",
                    trade.entry_bar,
                    trade.exit_bar,
                    n_bars,
                    extra=_DOMAIN,
                )
                results.append(None)
                continue

            # Slice holding period (inclusive both ends)
            high_slice: NDArray[np.float64] = high[trade.entry_bar : trade.exit_bar + 1]
            low_slice: NDArray[np.float64] = low[trade.entry_bar : trade.exit_bar + 1]

            # Skip if ALL bars NaN (design D-3)
            if np.all(np.isnan(high_slice)) or np.all(np.isnan(low_slice)):
                logger.warning(
                    "All high/low values are NaN in holding period: entry_bar=%d, exit_bar=%d",
                    trade.entry_bar,
                    trade.exit_bar,
                    extra=_DOMAIN,
                )
                results.append(None)
                continue

            results.append(TradeAnalyzer._compute_excursion_for_trade(trade, high_slice, low_slice))

        return results

    # -- 6.3: finer-resolution re-mapping ---------------------------------

    @staticmethod
    def _remap_to_finer_resolution(
        trades: list[TradeRecord],
        coarse_df: pd.DataFrame,
        fine_df: pd.DataFrame,
        coarse_bar_size: str,
    ) -> tuple[NDArray[np.float64], NDArray[np.float64], list[tuple[int, int]]]:
        """Map coarse-bar trade indices to fine-resolution bar ranges.

        Returns ``(fine_high, fine_low, mapped_ranges)`` where each element
        of *mapped_ranges* is an ``(entry_idx, exit_idx)`` pair into the fine
        arrays, or ``(-1, -1)`` if no fine bars fall within the trade span.

        Reqs: 4.1-4.6
        """
        fine_high: NDArray[np.float64] = DataFrameAdapter.extract(fine_df, "high")
        fine_low: NDArray[np.float64] = DataFrameAdapter.extract(fine_df, "low")

        coarse_duration: pd.Timedelta = pd.Timedelta(seconds=BAR_PERIOD_SECONDS[coarse_bar_size])
        coarse_index: pd.DatetimeIndex = coarse_df.index
        fine_index: pd.DatetimeIndex = fine_df.index

        mapped_ranges: list[tuple[int, int]] = []

        for trade in trades:
            # Bounds check against coarse DataFrame
            if trade.entry_bar >= len(coarse_index) or trade.exit_bar >= len(coarse_index):
                logger.warning(
                    "Trade bar indices exceed coarse DataFrame: entry_bar=%d, exit_bar=%d, len=%d",
                    trade.entry_bar,
                    trade.exit_bar,
                    len(coarse_index),
                    extra=_DOMAIN,
                )
                mapped_ranges.append((-1, -1))
                continue

            span_start: pd.Timestamp = coarse_index[trade.entry_bar]
            span_end: pd.Timestamp = coarse_index[trade.exit_bar] + coarse_duration

            mask: NDArray[np.bool_] = (fine_index >= span_start) & (fine_index < span_end)
            fine_positions: NDArray[np.intp] = np.where(mask)[0]

            if len(fine_positions) == 0:
                logger.warning(
                    "Zero fine-resolution bars in mapped span: entry_bar=%d, exit_bar=%d, span=[%s, %s)",
                    trade.entry_bar,
                    trade.exit_bar,
                    span_start,
                    span_end,
                    extra=_DOMAIN,
                )
                mapped_ranges.append((-1, -1))
                continue

            mapped_ranges.append((int(fine_positions[0]), int(fine_positions[-1])))

        return fine_high, fine_low, mapped_ranges

    # -- 6.4: entry-factor dispatch ---------------------------------------

    @staticmethod
    def _compute_entry_factors(
        trades: list[TradeRecord],
        price_df: pd.DataFrame,
        config: EntryFactorConfig,
    ) -> list[float | None]:
        """Compute indicator value at each trade's entry bar.

        Returns a list parallel to *trades* where each element is the
        indicator value at the entry bar or ``None`` if the value is NaN
        (e.g. warmup period).

        Reqs: 8.1-8.7
        """
        if config.indicator_name not in INDICATOR_DISPATCH:
            msg = (
                f"Unknown indicator '{config.indicator_name}' in entry factor config. "
                f"Available: {sorted(INDICATOR_DISPATCH.keys())}"
            )
            raise TradeAnalysisError(msg)

        func, input_columns, is_multi, num_outputs = INDICATOR_DISPATCH[config.indicator_name]

        # Validate output_index for multi-output indicators
        if is_multi and config.output_index >= num_outputs:
            msg = (
                f"output_index {config.output_index} out of range for indicator "
                f"'{config.indicator_name}' which produces {num_outputs} outputs"
            )
            raise TradeAnalysisError(msg)

        # Extract arrays via DataFrameAdapter (contracts.md S3)
        try:
            arrays: list[NDArray[np.float64]] = [DataFrameAdapter.extract(price_df, col) for col in input_columns]
        except (KeyError, TypeError) as exc:
            msg = f"Failed to extract columns {input_columns} for '{config.indicator_name}': {exc}"
            raise TradeAnalysisError(msg) from exc

        # Call indicator function
        try:
            result: Any = func(*arrays, **config.params)
        except (ValueError, TypeError) as exc:
            msg = f"Indicator '{config.indicator_name}' failed with params {config.params}: {exc}"
            raise TradeAnalysisError(msg) from exc

        # Select output for multi-output indicators
        indicator_values: NDArray[np.float64] = result[config.output_index] if is_multi else result

        # Extract value at each trade's entry bar (Req 8.4)
        factors: list[float | None] = []
        for trade in trades:
            if trade.entry_bar >= len(indicator_values):
                factors.append(None)
                continue
            val: float = float(indicator_values[trade.entry_bar])
            factors.append(val if math.isfinite(val) else None)

        return factors

    # -- 6.5: aggregate statistics ----------------------------------------

    @staticmethod
    def _compute_aggregate_stats(values: NDArray[np.float64]) -> AggregateStats:
        """Compute descriptive statistics for an excursion value array.

        Filters out NaN/Inf before computation.  Returns ``AggregateStats()``
        with all-``None`` fields if no valid values remain.

        Req 9.1
        """
        valid: NDArray[np.float64] = values[np.isfinite(values)]

        if len(valid) == 0:
            return AggregateStats()

        return AggregateStats(
            mean=float(np.mean(valid)),
            median=float(np.median(valid)),
            std=float(np.std(valid, ddof=1)) if len(valid) > 1 else 0.0,
            pct_10=float(np.percentile(valid, 10)),
            pct_25=float(np.percentile(valid, 25)),
            pct_75=float(np.percentile(valid, 75)),
            pct_90=float(np.percentile(valid, 90)),
        )

    # -- 12.1: chart generation -------------------------------------------

    @staticmethod
    def _build_scatter(
        x_vals: list[float],
        y_vals: list[float],
        title: str,
        x_title: str,
        y_title: str,
        marker_colors: list[float | None] | list[str] | None = None,
        colorscale: str | None = None,
        colorbar_title: str | None = None,
    ) -> Any:
        """Build a scatter plot with linear regression overlay.

        Regression line shows slope, intercept, and R-squared rounded
        to 4 decimal places (Req 6.4).  Skipped on degenerate data.
        """
        import plotly.graph_objects as go  # type: ignore[import-untyped]

        fig = go.Figure()
        marker_cfg: dict[str, Any] = {}
        if marker_colors is not None and colorscale is not None:
            marker_cfg = {"color": marker_colors, "colorscale": colorscale, "showscale": True}
            if colorbar_title:
                marker_cfg["colorbar"] = {"title": colorbar_title}
        elif marker_colors is not None:
            marker_cfg = {"color": marker_colors}

        fig.add_trace(
            go.Scatter(
                x=x_vals,
                y=y_vals,
                mode="markers",
                marker=marker_cfg or None,
                name="Trades",
            )
        )

        # Regression overlay (Req 6.4)
        x_arr = np.array(x_vals, dtype=np.float64)
        y_arr = np.array(y_vals, dtype=np.float64)
        # Filter to finite pairs only to avoid LAPACK DLASCLS warnings
        finite_mask: NDArray[np.bool_] = np.isfinite(x_arr) & np.isfinite(y_arr)
        x_finite: NDArray[np.float64] = x_arr[finite_mask]
        y_finite: NDArray[np.float64] = y_arr[finite_mask]
        if len(x_finite) >= _MIN_POINTS_FOR_REGRESSION:
            x_std: float = float(np.std(x_finite))
            y_std: float = float(np.std(y_finite))
            if x_std < _REGRESSION_STD_FLOOR or y_std < _REGRESSION_STD_FLOOR:
                logger.debug("Regression skipped (near-constant data) for %s", title, extra=_DOMAIN)
            else:
                try:
                    coeffs: NDArray[np.float64] = np.polyfit(x_finite, y_finite, 1)
                    slope, intercept = float(coeffs[0]), float(coeffs[1])
                    r_matrix: NDArray[np.float64] = np.corrcoef(x_finite, y_finite)
                    r_sq = float(r_matrix[0, 1] ** 2) if np.isfinite(r_matrix[0, 1]) else 0.0
                    x_line = [float(np.min(x_finite)), float(np.max(x_finite))]
                    y_line = [slope * x_line[0] + intercept, slope * x_line[1] + intercept]
                    fig.add_trace(
                        go.Scatter(
                            x=x_line,
                            y=y_line,
                            mode="lines",
                            line={"color": "black", "dash": "dash", "width": 1},
                            name=f"slope={slope:.4f}, intcpt={intercept:.4f}, R\u00b2={r_sq:.4f}",
                        )
                    )
                except (np.linalg.LinAlgError, ValueError, FloatingPointError):
                    logger.debug("Regression skipped (degenerate data) for %s", title, extra=_DOMAIN)

        fig.update_layout(title=title, xaxis_title=x_title, yaxis_title=y_title)
        return fig

    @staticmethod
    def _build_histogram(
        values: NDArray[np.float64],
        title: str,
        x_title: str,
        bins: int,
    ) -> Any:
        """Build a histogram with vertical mean line annotated to 2 dp (Req 7.3).

        Excludes NaN/Inf and logs a WARNING with the excluded count (Req 7.6).
        """
        import plotly.graph_objects as go  # type: ignore[import-untyped]

        valid: NDArray[np.float64] = values[np.isfinite(values)]
        excluded: int = len(values) - len(valid)
        if excluded > 0:
            logger.warning(
                "Excluded %d non-finite values from %s histogram",
                excluded,
                title,
                extra=_DOMAIN,
            )

        fig = go.Figure()
        fig.add_trace(go.Histogram(x=valid.tolist(), nbinsx=bins, name="Distribution"))

        if len(valid) > 0:
            mean_val: float = float(np.mean(valid))
            fig.add_vline(
                x=mean_val,
                line_dash="dash",
                line_color="red",
                annotation_text=f"Mean: {mean_val:.2f}",
                annotation_position="top right",
            )

        fig.update_layout(title=title, xaxis_title=x_title, yaxis_title="Count")
        return fig

    def _write_figure(self, fig: object, chart_name: str) -> list[str]:
        """Write a plotly figure to HTML (always) and PNG (when kaleido available).

        Mirrors ``ChartRenderer._write_figure()`` pattern from ``reporting.py``.
        NO ``fig.show()`` calls -- headless only (Req 6.6).

        Returns list of file paths relative to ``self._output_dir``.
        """
        import plotly.io as pio  # type: ignore[import-untyped]

        if self._output_dir is None:
            return []

        html_dir: Path = self._output_dir / "html"
        html_dir.mkdir(parents=True, exist_ok=True)

        paths: list[str] = []

        # Always write HTML
        html_path: Path = html_dir / f"{chart_name}.html"
        pio.write_html(fig, str(html_path))
        paths.append(str(html_path.relative_to(self._output_dir)))

        # Write PNG if kaleido available
        png_path: Path = self._output_dir / f"{chart_name}.png"
        try:
            fig.write_image(str(png_path), width=1200, height=700)  # type: ignore[attr-defined]
            paths.append(str(png_path.relative_to(self._output_dir)))
        except (ValueError, OSError, RuntimeError):
            logger.warning(
                "PNG export failed for %s (HTML still available)",
                chart_name,
                extra=_DOMAIN,
            )

        return paths

    def _generate_charts(
        self,
        records: list[ExcursionRecord],
        value_mode: str,
        base_name: str,
        histogram_bins: int,
        entry_factor: EntryFactorConfig | None = None,
    ) -> list[str]:
        """Generate scatter and histogram charts for excursion records.

        Returns list of chart file paths relative to ``self._output_dir``.
        Skips all charts if fewer than 2 qualifying trades (Req 6.8, 7.5).

        Reqs: 6.1-6.8, 7.1-7.7
        """
        if len(records) < _MIN_TRADES_FOR_CHARTS:
            logger.warning("Fewer than 2 qualifying trades; skipping chart generation", extra=_DOMAIN)
            return []

        if histogram_bins < 2 or histogram_bins > 200:  # noqa: PLR2004
            msg = f"histogram_bins must be in [2, 200], got {histogram_bins}"
            raise TradeAnalysisError(msg)

        mae_attr: str = _MODE_MAE_ATTR[value_mode]
        mfe_attr: str = _MODE_MFE_ATTR[value_mode]

        mae_vals: list[float] = [getattr(r, mae_attr) for r in records]
        mfe_vals: list[float] = [getattr(r, mfe_attr) for r in records]
        pnl_pct: list[float] = [
            (r.pnl / (r.entry_price * r.quantity)) * 100.0 if r.entry_price * r.quantity > 0 else 0.0 for r in records
        ]

        all_paths: list[str] = []

        # -- Entry-factor coloring for MAE/MFE-vs-PnL (Req 6.7) ----------
        ef_colors: list[float | None] | None = None
        ef_scale: str | None = None
        ef_title: str | None = None
        if entry_factor is not None:
            order = sorted(
                range(len(records)),
                key=lambda i: records[i].entry_factor_value
                if records[i].entry_factor_value is not None
                else float("-inf"),
            )
            mae_vals = [mae_vals[i] for i in order]
            mfe_vals_ordered: list[float] = [mfe_vals[i] for i in order]
            pnl_pct = [pnl_pct[i] for i in order]
            ef_colors = [
                records[i].entry_factor_value if records[i].entry_factor_value is not None else float("nan")
                for i in order
            ]
            ef_scale = "Viridis"
            ef_title = entry_factor.indicator_name
        else:
            mfe_vals_ordered = mfe_vals

        # 1. MAE-vs-PnL scatter (Req 6.1)
        fig_mae_pnl = self._build_scatter(
            mae_vals,
            pnl_pct,
            f"MAE vs PnL ({value_mode})",
            f"MAE ({value_mode})",
            "PnL (% entry)",
            marker_colors=ef_colors,
            colorscale=ef_scale,
            colorbar_title=ef_title,
        )
        all_paths.extend(self._write_figure(fig_mae_pnl, f"{base_name}_mae_vs_pnl"))

        # 2. MFE-vs-PnL scatter (Req 6.2)
        fig_mfe_pnl = self._build_scatter(
            mfe_vals_ordered,
            pnl_pct,
            f"MFE vs PnL ({value_mode})",
            f"MFE ({value_mode})",
            "PnL (% entry)",
            marker_colors=ef_colors,
            colorscale=ef_scale,
            colorbar_title=ef_title,
        )
        all_paths.extend(self._write_figure(fig_mfe_pnl, f"{base_name}_mfe_vs_pnl"))

        # 3. MAE-vs-MFE scatter — ALWAYS PnL-sign coloring (Req 6.3)
        pnl_colors: list[str] = ["green" if r.pnl > 0 else "red" for r in records]
        mae_raw: list[float] = [getattr(r, mae_attr) for r in records]
        mfe_raw: list[float] = [getattr(r, mfe_attr) for r in records]
        fig_mae_mfe = self._build_scatter(
            mae_raw,
            mfe_raw,
            f"MAE vs MFE ({value_mode})",
            f"MAE ({value_mode})",
            f"MFE ({value_mode})",
            marker_colors=pnl_colors,
        )
        all_paths.extend(self._write_figure(fig_mae_mfe, f"{base_name}_mae_vs_mfe"))

        # 4. MAE histogram (Req 7.1)
        mae_arr = np.array(mae_raw, dtype=np.float64)
        fig_mae_hist = self._build_histogram(
            mae_arr, f"MAE Distribution ({value_mode})", f"MAE ({value_mode})", histogram_bins
        )
        all_paths.extend(self._write_figure(fig_mae_hist, f"{base_name}_mae_hist"))

        # 5. MFE histogram (Req 7.2)
        mfe_arr = np.array(mfe_raw, dtype=np.float64)
        fig_mfe_hist = self._build_histogram(
            mfe_arr, f"MFE Distribution ({value_mode})", f"MFE ({value_mode})", histogram_bins
        )
        all_paths.extend(self._write_figure(fig_mfe_hist, f"{base_name}_mfe_hist"))

        return all_paths

    # -- 12.2: JSON persistence -------------------------------------------

    def _persist_json(self, result: TradeAnalysisResult, strategy_name: str, symbol: str) -> Path:
        """Write ``TradeAnalysisResult`` to JSON with atomic .tmp + rename.

        Reqs: 9.2, 9.5, 9.7
        """
        if self._output_dir is None:
            msg = "Cannot persist JSON: output_dir is None"
            raise TradeAnalysisError(msg)

        bar_slug: str = result.bar_size.replace(" ", "_")
        ts: str = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
        filename: str = f"{strategy_name}_{symbol}_{bar_slug}_{ts}.json"

        out_dir: Path = self._output_dir / strategy_name / symbol
        final_path: Path = out_dir / filename
        tmp_path: Path = out_dir / f".{filename}.tmp"

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(result.model_dump_json(indent=2), encoding="utf-8")
            tmp_path.replace(final_path)
        except OSError as exc:
            # Clean up partial .tmp on failure (Req 9.7)
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            msg = f"JSON persistence failed for {strategy_name}/{symbol}/{filename}: {exc}"
            raise TradeAnalysisError(msg) from exc

        return final_path

    # -- 12.3: SQLite persistence -----------------------------------------

    _CREATE_TABLE_SQL: str = """
        CREATE TABLE IF NOT EXISTS trade_analysis_results (
            run_id TEXT PRIMARY KEY,
            strategy_name TEXT NOT NULL,
            symbol TEXT NOT NULL,
            bar_size TEXT NOT NULL,
            price_bar_size TEXT,
            trade_count INTEGER NOT NULL,
            qualifying_trade_count INTEGER NOT NULL,
            mean_mae REAL,
            median_mae REAL,
            mean_mfe REAL,
            median_mfe REAL,
            optimal_stop_distance REAL,
            optimal_target_distance REAL,
            value_mode TEXT NOT NULL,
            entry_factor_name TEXT,
            created_at TEXT NOT NULL
        )
    """

    _CREATE_INDEX_SQL: str = "CREATE INDEX IF NOT EXISTS idx_ta_strategy ON trade_analysis_results(strategy_name)"

    _INSERT_SQL: str = """
        INSERT INTO trade_analysis_results (
            run_id, strategy_name, symbol, bar_size, price_bar_size,
            trade_count, qualifying_trade_count,
            mean_mae, median_mae, mean_mfe, median_mfe,
            optimal_stop_distance, optimal_target_distance,
            value_mode, entry_factor_name, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    def _persist_sqlite(self, result: TradeAnalysisResult) -> None:
        """Insert analysis summary into ``trade_analysis_results`` table.

        Append-only: each ``analyze()`` call inserts a new row (Req 9.3).
        All values use ``?`` parameterized queries -- no string formatting.

        Reqs: 9.3, 9.7
        """
        if self._registry_db_path is None:
            msg = "Cannot persist to SQLite: registry_db_path is None"
            raise TradeAnalysisError(msg)

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(self._registry_db_path))
            conn.execute(self._CREATE_TABLE_SQL)
            conn.execute(self._CREATE_INDEX_SQL)

            ef_name: str | None = (
                result.entry_factor_config.indicator_name if result.entry_factor_config is not None else None
            )

            conn.execute(
                self._INSERT_SQL,
                (
                    result.run_id,
                    result.strategy_name,
                    result.symbol,
                    result.bar_size,
                    result.price_bar_size,
                    result.total_trade_count,
                    result.qualifying_trade_count,
                    result.mae_stats.mean,
                    result.mae_stats.median,
                    result.mfe_stats.mean,
                    result.mfe_stats.median,
                    result.optimal_stop_distance,
                    result.optimal_target_distance,
                    result.value_mode,
                    ef_name,
                    result.created_at,
                ),
            )
            conn.commit()
        except sqlite3.Error as exc:
            msg = f"SQLite persistence failed for run_id={result.run_id}: {exc}"
            raise TradeAnalysisError(msg) from exc
        finally:
            if conn is not None:
                conn.close()

    # -- 15.1: full analysis orchestration --------------------------------

    def analyze(  # noqa: PLR0912, PLR0913, PLR0915
        self,
        trades: list[TradeRecord],
        price_df: pd.DataFrame,
        bar_size: str,
        strategy_name: str,
        symbol: str,
        value_mode: str = "percent_entry",
        price_bar_size: str | None = None,
        finer_price_df: pd.DataFrame | None = None,
        entry_factor: EntryFactorConfig | None = None,
        histogram_bins: int = 30,
    ) -> TradeAnalysisResult:
        """Run the full MAE/MFE analysis pipeline.

        Orchestrates excursion computation, optional finer-resolution
        re-mapping, entry-factor tagging, aggregate statistics, chart
        generation, and dual-target persistence (JSON + SQLite).

        Reqs: 1.4, 1.7, 3.5, 3.6, 4.1-4.5, 5.4, 7.7, 9.1-9.7
        """
        t_start: float = time.perf_counter()
        run_id: str = str(uuid.uuid4())

        # ── Input validation ──────────────────────────────────────────────
        if not trades:
            msg = "trades list is empty (Req 1.7)"
            raise TradeAnalysisError(msg)
        if value_mode not in _VALID_VALUE_MODES:
            msg = f"Invalid value_mode '{value_mode}'. Valid: {sorted(_VALID_VALUE_MODES)}"
            raise TradeAnalysisError(msg)
        if bar_size not in VALID_BAR_SIZES:
            msg = f"Invalid bar_size '{bar_size}'. Valid: {sorted(VALID_BAR_SIZES)}"
            raise TradeAnalysisError(msg)

        # ── Finer-resolution validation ───────────────────────────────────
        use_finer: bool = False
        if price_bar_size is not None:
            if price_bar_size not in VALID_BAR_SIZES:
                msg = f"Invalid price_bar_size '{price_bar_size}'"
                raise TradeAnalysisError(msg)
            if BAR_PERIOD_SECONDS[price_bar_size] >= BAR_PERIOD_SECONDS[bar_size]:
                msg = f"price_bar_size '{price_bar_size}' must be finer than bar_size '{bar_size}'"
                raise TradeAnalysisError(msg)
            use_finer = finer_price_df is not None
            if not use_finer:
                logger.warning(
                    "finer_price_df not provided; falling back to backtest bar size",
                    extra=_DOMAIN,
                )

        # ── Excursion computation ─────────────────────────────────────────
        if use_finer and finer_price_df is not None:
            excursions = self._compute_finer_excursions(trades, price_df, finer_price_df, bar_size)
        else:
            high_arr: NDArray[np.float64] = DataFrameAdapter.extract(price_df, "high")
            low_arr: NDArray[np.float64] = DataFrameAdapter.extract(price_df, "low")
            excursions = self._compute_excursions(trades, high_arr, low_arr, len(price_df))

        # ── Entry-factor tagging ──────────────────────────────────────────
        if entry_factor is not None:
            factors: list[float | None] = self._compute_entry_factors(trades, price_df, entry_factor)
            excursions = [
                rec.model_copy(update={"entry_factor_value": factors[i]}) if rec is not None else None
                for i, rec in enumerate(excursions)
            ]

        # ── Separate qualifying from skipped ──────────────────────────────
        qualifying: list[ExcursionRecord] = [r for r in excursions if r is not None]
        skipped_count: int = len(excursions) - len(qualifying)

        # ── Aggregate statistics ──────────────────────────────────────────
        mae_attr: str = _MODE_MAE_ATTR[value_mode]
        mfe_attr: str = _MODE_MFE_ATTR[value_mode]

        if qualifying:
            mae_values: NDArray[np.float64] = np.array([getattr(r, mae_attr) for r in qualifying], dtype=np.float64)
            mfe_values: NDArray[np.float64] = np.array([getattr(r, mfe_attr) for r in qualifying], dtype=np.float64)
        else:
            mae_values = np.array([], dtype=np.float64)
            mfe_values = np.array([], dtype=np.float64)

        mae_stats: AggregateStats = self._compute_aggregate_stats(mae_values)
        mfe_stats: AggregateStats = self._compute_aggregate_stats(mfe_values)

        # Optimal distances at 90th percentile (Req 9.1)
        opt_stop: float | None = mae_stats.pct_90
        opt_target: float | None = mfe_stats.pct_90

        # ── Charts ────────────────────────────────────────────────────────
        chart_files: list[str] = []
        if self._output_dir is not None and qualifying:
            base_name: str = f"{strategy_name}_{symbol}_{bar_size.replace(' ', '_')}"
            chart_files = self._generate_charts(qualifying, value_mode, base_name, histogram_bins, entry_factor)

        # ── Persistence ───────────────────────────────────────────────────
        now_iso: str = datetime.now(tz=UTC).isoformat()
        ts_start_str: str = str(price_df.index[0]) if len(price_df) > 0 else ""
        ts_end_str: str = str(price_df.index[-1]) if len(price_df) > 0 else ""

        result = TradeAnalysisResult(
            run_id=run_id,
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            price_bar_size=price_bar_size,
            value_mode=value_mode,
            analysis_start=ts_start_str,
            analysis_end=ts_end_str,
            total_trade_count=len(trades),
            qualifying_trade_count=len(qualifying),
            skipped_trade_count=skipped_count,
            excursion_records=qualifying,
            mae_stats=mae_stats,
            mfe_stats=mfe_stats,
            optimal_stop_distance=opt_stop,
            optimal_target_distance=opt_target,
            chart_files=chart_files,
            entry_factor_config=entry_factor,
            created_at=now_iso,
            computation_seconds=round(time.perf_counter() - t_start, 3),
        )

        if self._output_dir is not None:
            self._persist_json(result, strategy_name, symbol)
        if self._registry_db_path is not None:
            self._persist_sqlite(result)

        logger.info(
            "MAE/MFE analysis complete: strategy=%s, symbol=%s, qualifying=%d/%d, %.3fs",
            strategy_name,
            symbol,
            len(qualifying),
            len(trades),
            result.computation_seconds,
            extra=_DOMAIN,
        )
        return result

    # -- helper: fine-resolution excursion path ---------------------------

    def _compute_finer_excursions(
        self,
        trades: list[TradeRecord],
        coarse_df: pd.DataFrame,
        fine_df: pd.DataFrame,
        coarse_bar_size: str,
    ) -> list[ExcursionRecord | None]:
        """Compute excursions using fine-resolution price data.

        Maps coarse-bar trade indices to fine-resolution ranges, then
        computes excursions from the finer high/low arrays.
        """
        fine_high, fine_low, mapped_ranges = self._remap_to_finer_resolution(
            trades,
            coarse_df,
            fine_df,
            coarse_bar_size,
        )

        results: list[ExcursionRecord | None] = []
        for trade, (fs, fe) in zip(trades, mapped_ranges, strict=True):
            if fs == -1:
                results.append(None)
                continue

            h_slice: NDArray[np.float64] = fine_high[fs : fe + 1]
            l_slice: NDArray[np.float64] = fine_low[fs : fe + 1]

            if np.all(np.isnan(h_slice)) or np.all(np.isnan(l_slice)):
                results.append(None)
                continue

            results.append(TradeAnalyzer._compute_excursion_for_trade(trade, h_slice, l_slice))

        return results


# ---------------------------------------------------------------------------
# Adapter functions
# ---------------------------------------------------------------------------


def adapt_from_numpy(
    trade_records: NDArray[Any],
    close_prices: NDArray[np.float64],
    side: str | list[str],
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert ``TRADE_RECORD_DTYPE`` structured array to validated ``TradeRecord`` list.

    Reqs: 2.1, 2.5, 2.6
    """
    # Empty array (Req 2.5)
    if len(trade_records) == 0:
        return []

    # Validate dtype
    if trade_records.dtype != TRADE_RECORD_DTYPE:
        msg = f"trade_records dtype mismatch: expected {TRADE_RECORD_DTYPE}, got {trade_records.dtype}"
        raise TradeAnalysisError(msg)

    # Validate quantity parameter
    if not math.isfinite(quantity) or quantity <= 0.0:
        msg = f"quantity must be positive and finite, got {quantity}"
        raise TradeAnalysisError(msg)

    # Validate close_prices coverage (Req 2.6)
    max_exit: int = int(np.max(trade_records["exit_bar"]))
    if max_exit >= len(close_prices):
        msg = (
            f"close_prices has {len(close_prices)} bars but max exit_bar is {max_exit}. "
            f"close_prices must cover all trade exit bars."
        )
        raise TradeAnalysisError(msg)

    # Broadcast side
    if isinstance(side, str):
        sides: list[str] = [side] * len(trade_records)
    else:
        if len(side) != len(trade_records):
            msg = f"side list length ({len(side)}) != trade_records length ({len(trade_records)})"
            raise TradeAnalysisError(msg)
        sides = list(side)

    # Convert records
    result: list[TradeRecord] = []
    for i, rec in enumerate(trade_records):
        entry_bar: int = int(rec["entry_bar"])
        exit_bar: int = int(rec["exit_bar"])
        entry_price: float = float(rec["entry_price"])
        exit_price: float = float(rec["exit_price"])
        pnl: float = float(rec["pnl"])

        # Per-record validation (Req 2.6)
        if not math.isfinite(entry_price) or not math.isfinite(exit_price) or not math.isfinite(pnl):
            msg = (
                f"Record {i}: non-finite value detected (entry_price={entry_price}, exit_price={exit_price}, pnl={pnl})"
            )
            raise TradeAnalysisError(msg)

        if entry_price <= 0.0 or exit_price <= 0.0:
            msg = f"Record {i}: non-positive price (entry_price={entry_price}, exit_price={exit_price})"
            raise TradeAnalysisError(msg)

        if entry_bar > exit_bar:
            msg = f"Record {i}: entry_bar ({entry_bar}) > exit_bar ({exit_bar})"
            raise TradeAnalysisError(msg)

        trade_side: str = sides[i]
        if trade_side not in ("LONG", "SHORT"):
            msg = f"Record {i}: invalid side '{trade_side}', must be 'LONG' or 'SHORT'"
            raise TradeAnalysisError(msg)

        result.append(
            TradeRecord(
                entry_bar=entry_bar,
                exit_bar=exit_bar,
                entry_price=entry_price,
                exit_price=exit_price,
                side=trade_side,
                pnl=pnl,
                quantity=quantity,
                position_size=entry_price * quantity,
            )
        )

    return result


def adapt_from_zipline(
    trade_records: NDArray[Any],
    close_prices: NDArray[np.float64],
    side: str | list[str],
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert Zipline/VectorbtPortfolioAdapter trade records to ``TradeRecord`` list.

    Delegates to ``adapt_from_numpy()`` -- the ``TRADE_RECORD_DTYPE`` format
    is shared across vectorbt, Zipline, and NumPy fallback simulation paths.

    Req 2.2
    """
    return adapt_from_numpy(trade_records, close_prices, side, quantity)


def adapt_from_adhoc(
    trade_records: NDArray[Any],
    close_prices: NDArray[np.float64],
    side: str | list[str],
    quantity: float = 1.0,
) -> list[TradeRecord]:
    """Convert ad-hoc backtest trade records to ``TradeRecord`` list.

    Delegates to ``adapt_from_numpy()``.  Note that ``AdhocBacktestResult``
    does not expose individual trade records directly -- the caller must
    pass the ``TRADE_RECORD_DTYPE`` array obtained from the underlying
    simulation runner.

    Req 2.3
    """
    return adapt_from_numpy(trade_records, close_prices, side, quantity)


def _validate_csv_row(i: int, row: dict[str, str]) -> TradeRecord:
    """Parse and validate a single CSV row into a ``TradeRecord``.

    Raises ``TradeAnalysisError`` with the row index for any field-level
    validation failure.

    Reqs: 2.4, 2.6
    """
    try:
        entry_bar: int = int(row["entry_bar"])
        exit_bar: int = int(row["exit_bar"])
        entry_price: float = float(row["entry_price"])
        exit_price: float = float(row["exit_price"])
        side_val: str = row["side"].strip()
        pnl: float = float(row["pnl"])
        qty: float = float(row["quantity"])
    except (ValueError, KeyError) as exc:
        msg = f"Row {i}: failed to parse field: {exc}"
        raise TradeAnalysisError(msg) from exc

    if not math.isfinite(entry_price) or not math.isfinite(exit_price) or not math.isfinite(pnl):
        msg = f"Row {i}: non-finite value (entry_price={entry_price}, exit_price={exit_price}, pnl={pnl})"
        raise TradeAnalysisError(msg)

    if not math.isfinite(qty):
        msg = f"Row {i}: non-finite quantity ({qty})"
        raise TradeAnalysisError(msg)

    if entry_price <= 0.0 or exit_price <= 0.0:
        msg = f"Row {i}: non-positive price (entry_price={entry_price}, exit_price={exit_price})"
        raise TradeAnalysisError(msg)

    if qty <= 0.0:
        msg = f"Row {i}: non-positive quantity ({qty})"
        raise TradeAnalysisError(msg)

    if entry_bar < 0 or exit_bar < 0:
        msg = f"Row {i}: negative bar index (entry_bar={entry_bar}, exit_bar={exit_bar})"
        raise TradeAnalysisError(msg)

    if entry_bar > exit_bar:
        msg = f"Row {i}: entry_bar ({entry_bar}) > exit_bar ({exit_bar})"
        raise TradeAnalysisError(msg)

    if side_val not in ("LONG", "SHORT"):
        msg = f"Row {i}: invalid side '{side_val}', must be 'LONG' or 'SHORT'"
        raise TradeAnalysisError(msg)

    return TradeRecord(
        entry_bar=entry_bar,
        exit_bar=exit_bar,
        entry_price=entry_price,
        exit_price=exit_price,
        side=side_val,
        pnl=pnl,
        quantity=qty,
    )


def adapt_from_csv(csv_path: Path) -> list[TradeRecord]:
    """Read a CSV file and produce a validated ``TradeRecord`` list.

    Required columns: ``entry_bar, exit_bar, entry_price, exit_price,
    side, pnl, quantity``.  Extra columns are silently ignored (Req 2.4).

    Reqs: 2.4, 2.5, 2.6, 2.7, NFR-4
    """
    # Safety: regular file check (Req 2.7)
    if not csv_path.is_file():
        msg = f"CSV path is not a regular file: {csv_path}"
        raise TradeAnalysisError(msg)

    # Safety: size check (Req 2.7)
    file_size: int = csv_path.stat().st_size
    if file_size > _CSV_MAX_SIZE_BYTES:
        msg = f"CSV file exceeds {_CSV_MAX_SIZE_BYTES // (1024 * 1024)} MB limit: {file_size:,} bytes"
        raise TradeAnalysisError(msg)

    with csv_path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)

        if reader.fieldnames is None:
            msg = f"CSV file is empty or has no header: {csv_path}"
            raise TradeAnalysisError(msg)

        # Validate header (Req 2.7)
        header_set: frozenset[str] = frozenset(reader.fieldnames)
        missing: frozenset[str] = _CSV_REQUIRED_COLUMNS - header_set
        if missing:
            msg = f"CSV missing required columns: {sorted(missing)}"
            raise TradeAnalysisError(msg)

        return [_validate_csv_row(i, row) for i, row in enumerate(reader)]
