"""Vectorbt Screener — SweepEngine and VectorbtAdapter.

Orchestrates the full parameter sweep pipeline: loads historical data from
ParquetStore, constructs indicator arrays, applies signal rules, runs vectorized
simulation (via vectorbt or NumPy fallback), computes metrics, ranks candidates,
validates top-N on out-of-sample data, and serializes results to JSON.

Invoked exclusively from research.py — never loaded in live execution environment.
All vectorbt imports are deferred (function-scope only) for live isolation.

No imports from src/live/, src/dashboard/, or src/notifications/.
"""

from __future__ import annotations

import hashlib
import logging
import time
from datetime import UTC, datetime
from math import floor, isnan
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field

from src.backtest._numpy_fallback import simulate_next_open, simulate_portfolio
from src.backtest.metrics import MetricsCalculator, format_stats
from src.backtest.parameter_sweep import (
    AllOf,
    AnyOf,
    CrossAbove,
    CrossBelow,
    IndicatorDef,
    ParameterSpace,
    RankingEngine,
    SweepConfig,
    ThresholdAbove,
    ThresholdBelow,
    TimeInBars,
    build_param_grid,
)
from src.core.errors import SweepConfigurationError, SweepExecutionError
from src.strategy.validation_gate import verify_strategy_determinism


if TYPE_CHECKING:
    from numpy.typing import NDArray

    from src.backtest.parameter_sweep import AnySignalRule
    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore

__all__: list[str] = [
    "DataAvailabilityReport",
    "MetricsProfile",
    "PerformanceProfile",
    "SweepEngine",
    "SweepMetadata",
    "SweepOutput",
    "VectorbtAdapter",
]

logger = logging.getLogger(__name__)

SWEEP_FILL_RULES = 2
"""Version of the fill rules, saved with sweep results. Runs of different versions are not comparable.

1: filled at the close of the signal. 2: at the next open, commission per order.
"""

_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}


# ── Output Data Models (Task 8.4) ────────────────────────────────────────────


class DataAvailabilityReport(BaseModel):
    """Report of data availability status per symbol."""

    model_config = {"frozen": True}

    fully_available: list[str] = Field(default_factory=list)
    partially_available: dict[str, str] = Field(default_factory=dict)
    missing: list[str] = Field(default_factory=list)


class SweepMetadata(BaseModel):
    """Metadata for a completed parameter sweep."""

    model_config = {"frozen": True}

    strategy_name: str
    symbol: str
    bar_size: str
    sec_type: str
    source_hash: str
    timestamp: str
    oos_split_ratio: float
    total_combinations: int
    grid_batches: int
    data_start_date: str | None = None
    data_end_date: str | None = None
    fill_rules: int = 1
    """``SWEEP_FILL_RULES`` of the run. Results saved without it used version 1."""


class MetricsProfile(BaseModel):
    """Full institutional metric values for a candidate.

    All metrics use float|None where None means "not computable" (e.g., no trades,
    insufficient data). This serializes cleanly to JSON null — no NaN in output.
    Duration metrics (avg_winner_duration, avg_loser_duration, max_drawdown_duration,
    avg_drawdown_duration) are in hours.
    """

    model_config = {"frozen": True}

    # Core ratios (required — always computable from equity curve)
    sharpe: float | None = None
    sortino: float | None = None
    max_drawdown: float | None = None
    calmar: float | None = None
    win_rate: float | None = None
    profit_factor: float | None = None
    # Return metrics
    total_return: float | None = None
    cagr: float | None = None
    benchmark_return: float | None = None
    # Trade counts
    num_trades: float | None = None
    num_winners: float | None = None
    num_losers: float | None = None
    # Equity
    start_equity: float | None = None
    end_equity: float | None = None
    # Per-trade stats
    avg_win_pct: float | None = None
    avg_loss_pct: float | None = None
    avg_win_dollars: float | None = None
    avg_loss_dollars: float | None = None
    expectancy: float | None = None
    best_trade_pct: float | None = None
    worst_trade_pct: float | None = None
    best_trade_dollars: float | None = None
    worst_trade_dollars: float | None = None
    # Duration metrics (hours)
    avg_winner_duration: float | None = None
    avg_loser_duration: float | None = None
    avg_drawdown_duration: float | None = None
    max_drawdown_duration: float | None = None
    total_time_in_drawdown_hours: float | None = None
    # Drawdown
    avg_drawdown: float | None = None
    # Risk/exposure
    max_gross_exposure_pct: float | None = None
    return_mean: float | None = None
    return_volatility: float | None = None
    time_in_market_pct: float | None = None
    trade_return_mean: float | None = None
    trade_return_volatility: float | None = None
    # Open position
    open_trade_pnl: float | None = None


class PerformanceProfile(BaseModel):
    """Ranked candidate with IS and OOS metric profiles."""

    model_config = {"frozen": True}

    rank: int
    parameters: dict[str, float]
    is_metrics: MetricsProfile
    oos_metrics: MetricsProfile
    composite_score: float


class SweepOutput(BaseModel):
    """Root output model serialized to JSON per symbol."""

    model_config = {"frozen": True}

    metadata: SweepMetadata
    results: list[PerformanceProfile]


# ── VectorbtAdapter (Task 8.1) ────────────────────────────────────────────────


class VectorbtAdapter:
    """Translates declarative signal rules into vectorized boolean arrays.

    Computes indicators for all parameter values, applies signal rules,
    and runs portfolio simulation via vectorbt (primary) or NumPy fallback.

    When vectorbt is available, uses vbt.Portfolio.from_signals() for
    JIT-compiled speed. Falls back to the pure NumPy simulator when
    vectorbt/numba is not installed. Both paths give the same trades and
    equity: a signal on a close fills at the next open, and each order pays
    the commission of the cost settings.
    """

    def __init__(
        self,
        slippage_bps: float,
        commission_rate: float,
        commission_minimum: float,
        commission_maximum_pct: float,
        commission_model: str = "per_share",
    ) -> None:
        self._commission_model = commission_model
        self._slippage_bps = slippage_bps
        self._commission_rate = commission_rate
        self._commission_minimum = commission_minimum
        self._commission_maximum_pct = commission_maximum_pct
        self._vectorbt_available: bool | None = None

    def _is_vectorbt_available(self) -> bool:
        """Check if vectorbt is importable. Result is cached after first check."""
        if self._vectorbt_available is None:
            try:
                import vectorbt  # type: ignore[import-untyped]  # noqa: F401

                self._vectorbt_available = True
            except (ImportError, ValueError):
                # ImportError: vectorbt not installed
                # ValueError: plotly version incompatibility (scattermapbox → scattermap)
                self._vectorbt_available = False
        return self._vectorbt_available

    def execute_vectorized(
        self,
        price_data: dict[str, NDArray[np.float64]],
        param_grid: list[dict[str, float]],
        indicators: list[IndicatorDef],
        entry_rule: AnySignalRule,
        exit_rule: AnySignalRule,
        short_entry_rule: AnySignalRule | None = None,
        short_exit_rule: AnySignalRule | None = None,
    ) -> tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]:
        """Run vectorized backtest for all parameter combinations.

        Tries vectorbt first for JIT-compiled speed; falls back to NumPy
        if vectorbt is unavailable or raises an error.

        Supports long-only (default) and long+short modes. When short rules
        are provided, both directions are simulated with only one position
        at a time (no simultaneous long+short).

        *price_data* needs ``open`` as well as ``close``: orders fill at the open
        of the bar after the signal. A missing or unusable open raises
        ``SweepConfigurationError``.

        Returns (equity_curves_2d, trade_pnls_list, trade_records_list) where:
        - equity_curves_2d: shape (n_bars, n_combinations)
        - trade_pnls_list: list of 1-D arrays per combination
        - trade_records_list: list of structured arrays per combination
        """
        if not param_grid:
            n_bars = len(price_data.get("close", np.array([])))
            return np.empty((n_bars, 0), dtype=np.float64), [], []

        indicator_outputs = self._compute_indicators(price_data, indicators, param_grid)
        open_prices = self._opens(price_data)
        long_entries, long_exits, s_entries, s_exits = self._apply_signal_rules(
            indicator_outputs,
            entry_rule,
            exit_rule,
            param_grid,
            short_entry_rule=short_entry_rule,
            short_exit_rule=short_exit_rule,
        )

        close = price_data["close"]

        if self._is_vectorbt_available():
            try:
                return self._run_vectorbt_simulation(
                    close, long_entries, long_exits, s_entries, s_exits, open_prices=open_prices
                )
            except Exception as exc:
                logger.warning(
                    "[SYSTEM.DATA] vectorbt simulation failed, falling back to NumPy: %s",
                    exc,
                    extra=_DOMAIN,
                )

        return self._run_numpy_fallback(close, long_entries, long_exits, s_entries, s_exits, open_prices=open_prices)

    @staticmethod
    def _opens(price_data: dict[str, NDArray[np.float64]]) -> NDArray[np.float64]:
        """The open prices that orders fill at. There is no fall back to the close."""
        if "open" not in price_data:
            msg = "price_data has no 'open': the sweep engine fills at the open of the bar after the signal"
            raise SweepConfigurationError(msg)
        opens = np.asarray(price_data["open"], dtype=np.float64)
        if opens.shape != price_data["close"].shape or not np.all(np.isfinite(opens) & (opens > 0.0)):
            msg = "price_data 'open' must hold one positive, finite price for each close"
            raise SweepConfigurationError(msg)
        return opens

    def _compute_indicators(
        self,
        price_data: dict[str, NDArray[np.float64]],
        indicators: list[IndicatorDef],
        param_grid: list[dict[str, float]],
    ) -> dict[str, NDArray[np.float64]]:
        """Compute indicators for all parameter combinations.

        Returns dict mapping output_name to 2-D array (n_bars, n_combos).

        Handles two cases:
        - Parameterized indicators (param_key non-empty and in grid): computed
          per-combo with varying period values.
        - Non-parameterized indicators (param_key empty or not in grid): computed
          once and broadcast across all combos.

        Secondary inputs (e.g., volume for VWAP/OBV) are passed as keyword
        arguments matching the function's parameter names.
        """
        from src.indicators import core as indicator_lib

        n_bars = len(price_data.get("close", np.array([])))
        n_combos = len(param_grid)
        outputs: dict[str, NDArray[np.float64]] = {}

        for ind_def in indicators:
            func = getattr(indicator_lib, ind_def.func, None)
            if func is None:
                msg = f"Indicator function '{ind_def.func}' not found in src/indicators/core"
                raise SweepConfigurationError(msg)

            input_array = price_data[ind_def.input_col].astype(np.float64)

            # Gather secondary inputs as keyword arguments
            kwargs: dict[str, NDArray[np.float64]] = {}
            for arg_name, data_key in ind_def.secondary_inputs.items():
                if data_key not in price_data:
                    msg = (
                        f"Secondary input '{data_key}' for indicator '{ind_def.func}' "
                        f"not found in price_data (available: {list(price_data.keys())})"
                    )
                    raise SweepConfigurationError(msg)
                kwargs[arg_name] = price_data[data_key].astype(np.float64)

            # Determine if this indicator is parameterized from the grid
            is_parameterized = ind_def.param_key != "" and n_combos > 0 and ind_def.param_key in param_grid[0]

            if is_parameterized:
                # Compute per-combo with varying parameter value
                result_2d = np.empty((n_bars, n_combos), dtype=np.float64)
                for col_idx, params in enumerate(param_grid):
                    period = int(params[ind_def.param_key])
                    result_2d[:, col_idx] = func(input_array, period, **kwargs)
            else:
                # Non-parameterized: compute once, broadcast across all combos
                result_1d = func(input_array, **kwargs)
                if n_combos > 0:
                    result_2d = np.broadcast_to(result_1d.reshape(-1, 1), (n_bars, n_combos)).copy()  # type: ignore[assignment]
                else:
                    result_2d = np.empty((n_bars, 0), dtype=np.float64)

            outputs[ind_def.output_name] = result_2d

        return outputs

    def _apply_signal_rules(
        self,
        indicator_outputs: dict[str, NDArray[np.float64]],
        entry_rule: AnySignalRule,
        exit_rule: AnySignalRule,
        param_grid: list[dict[str, float]],
        short_entry_rule: AnySignalRule | None = None,
        short_exit_rule: AnySignalRule | None = None,
    ) -> tuple[NDArray[Any], NDArray[Any], NDArray[Any] | None, NDArray[Any] | None]:
        """Apply entry/exit rules to produce boolean signal arrays.

        Returns (long_entries, long_exits, short_entries, short_exits).
        short_entries/short_exits are None when no short rules are provided.
        All arrays have shape (n_bars, n_combos).
        """
        if not param_grid:
            empty = np.empty((0, 0), dtype=np.bool_)
            return empty, empty, None, None

        # Determine shape from first indicator output
        first_key = next(iter(indicator_outputs))
        n_bars, n_combos = indicator_outputs[first_key].shape

        entries = self._evaluate_rule(entry_rule, indicator_outputs, param_grid, n_bars, n_combos)
        exits = self._evaluate_rule(exit_rule, indicator_outputs, param_grid, n_bars, n_combos)

        # Apply TimeInBars mutual exclusion for long exits.
        # Check both direct TimeInBars and TimeInBars inside AnyOf.
        time_in_bars_rule = self._find_time_in_bars(exit_rule)
        if time_in_bars_rule is not None:
            entries, time_exits = self._apply_time_in_bars(entries, exits, time_in_bars_rule, param_grid)
            exits = exits | time_exits  # OR the time-based exits with signal-based exits

        # Short signals (None when no short rules provided)
        s_entries: NDArray[Any] | None = None
        s_exits: NDArray[Any] | None = None

        if short_entry_rule is not None and short_exit_rule is not None:
            s_entries = self._evaluate_rule(short_entry_rule, indicator_outputs, param_grid, n_bars, n_combos)
            s_exits = self._evaluate_rule(short_exit_rule, indicator_outputs, param_grid, n_bars, n_combos)

            # Apply TimeInBars for short exits
            short_time_rule = self._find_time_in_bars(short_exit_rule)
            if short_time_rule is not None:
                s_entries, short_time_exits = self._apply_time_in_bars(s_entries, s_exits, short_time_rule, param_grid)
                s_exits = s_exits | short_time_exits

        return entries, exits, s_entries, s_exits

    def _evaluate_rule(  # noqa: PLR0911
        self,
        rule: AnySignalRule,
        indicator_outputs: dict[str, NDArray[np.float64]],
        param_grid: list[dict[str, float]],
        n_bars: int,
        n_combos: int,
    ) -> NDArray[Any]:
        """Evaluate a single signal rule into a boolean array."""
        if isinstance(rule, CrossAbove):
            a = indicator_outputs[rule.indicator_a]
            b = indicator_outputs[rule.indicator_b]
            prev_below = np.zeros((n_bars, n_combos), dtype=np.bool_)
            prev_below[1:] = a[:-1] <= b[:-1]
            curr_above = a > b
            return prev_below & curr_above

        if isinstance(rule, CrossBelow):
            a = indicator_outputs[rule.indicator_a]
            b = indicator_outputs[rule.indicator_b]
            prev_above = np.zeros((n_bars, n_combos), dtype=np.bool_)
            prev_above[1:] = a[:-1] >= b[:-1]
            curr_below = a < b
            return prev_above & curr_below

        if isinstance(rule, ThresholdAbove):
            ind = indicator_outputs[rule.indicator]
            thresholds = np.array([params[rule.threshold_param] for params in param_grid], dtype=np.float64)
            return ind > thresholds[np.newaxis, :]

        if isinstance(rule, ThresholdBelow):
            ind = indicator_outputs[rule.indicator]
            thresholds = np.array([params[rule.threshold_param] for params in param_grid], dtype=np.float64)
            return ind < thresholds[np.newaxis, :]

        if isinstance(rule, TimeInBars):
            # TimeInBars as entry rule doesn't make logical sense, return all-False
            return np.zeros((n_bars, n_combos), dtype=np.bool_)

        if isinstance(rule, AnyOf):
            # OR-combine all sub-rules: fire when ANY sub-rule triggers
            combined = np.zeros((n_bars, n_combos), dtype=np.bool_)
            for sub_rule in rule.rules:
                sub_result = self._evaluate_rule(sub_rule, indicator_outputs, param_grid, n_bars, n_combos)
                combined |= sub_result
            return combined

        if isinstance(rule, AllOf):
            # AND-combine all sub-rules: fire when ALL sub-rules trigger simultaneously
            combined = np.ones((n_bars, n_combos), dtype=np.bool_)
            for sub_rule in rule.rules:
                sub_result = self._evaluate_rule(sub_rule, indicator_outputs, param_grid, n_bars, n_combos)
                combined &= sub_result
            return combined

        return np.zeros((n_bars, n_combos), dtype=np.bool_)

    @staticmethod
    def _find_time_in_bars(rule: AnySignalRule) -> TimeInBars | None:
        """Extract a TimeInBars rule from a direct, AnyOf-wrapped, or AllOf-wrapped rule."""
        if isinstance(rule, TimeInBars):
            return rule
        if isinstance(rule, AnyOf | AllOf):
            for sub in rule.rules:
                if isinstance(sub, TimeInBars):
                    return sub
        return None

    def _apply_time_in_bars(
        self,
        entries: NDArray[np.float64],
        exits: NDArray[np.float64],  # noqa: ARG002
        exit_rule: TimeInBars,
        param_grid: list[dict[str, float]],
    ) -> tuple[NDArray[np.float64], NDArray[Any]]:
        """Apply TimeInBars exit: forced exit after N bars held.

        Entry signals are NOT suppressed — the portfolio simulation's own
        position tracking (can't enter while already in position) handles
        duplicate entry signals naturally. This method only inserts exit
        signals at the appropriate bar offset from each entry.
        """
        n_bars, n_combos = entries.shape
        new_exits = np.zeros((n_bars, n_combos), dtype=np.bool_)

        for col in range(n_combos):
            bar_count = int(param_grid[col].get(exit_rule.bar_count_param, 1))
            in_position = False
            entry_bar = -1

            for i in range(n_bars):
                if not in_position and entries[i, col]:
                    in_position = True
                    entry_bar = i

                if in_position and (i - entry_bar) >= bar_count:
                    new_exits[i, col] = True
                    in_position = False

        return entries, new_exits

    def _run_vectorbt_simulation(  # noqa: PLR0915
        self,
        close: NDArray[np.float64],
        entries: NDArray[np.float64],
        exits: NDArray[np.float64],
        short_entries: NDArray[np.float64] | None = None,
        short_exits: NDArray[np.float64] | None = None,
        *,
        open_prices: NDArray[np.float64],
    ) -> tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]:
        """Run vectorbt Portfolio.from_signals() with friction applied.

        Uses vectorbt's JIT-compiled simulation for speed on large grids.

        Commission depends on the size of each order, which vectorbt cannot
        express: the NumPy simulator runs first, and vectorbt gets the orders it
        filled, their open prices and the fee of each as ``fixed_fees``.

        Slippage: exact bps → fraction conversion (identical model to NumPy path).

        Direction: 'both' when short signals provided, otherwise 'longonly'.

        Returns
        -------
        tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]
            (equity_curves_2d, trade_pnls_list, trade_records_list)
        """
        import vectorbt as vbt

        from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE

        n_bars = len(close)
        n_combos = entries.shape[1] if entries.ndim > 1 else 1

        if n_combos == 0:
            return np.empty((n_bars, 0), dtype=np.float64), [], []

        # Convert friction parameters to vectorbt format
        slippage_frac = self._slippage_bps / 10_000.0

        # Reshape close for broadcasting if entries/exits are 2-D
        if entries.ndim > 1 and close.ndim == 1:
            close_2d = np.broadcast_to(close.reshape(-1, 1), (n_bars, n_combos)).copy()
        else:
            close_2d = close

        fees = np.zeros((n_bars, n_combos), dtype=np.float64)
        long_in, long_out, short_in, short_out = (np.zeros((n_bars, n_combos), dtype=np.bool_) for _ in range(4))
        for col in range(n_combos):
            run = simulate_next_open(
                close,
                entries[:, col],
                exits[:, col],
                self._slippage_bps,
                self._commission_rate,
                self._commission_minimum,
                self._commission_maximum_pct,
                short_entries=short_entries[:, col] if short_entries is not None else None,
                short_exits=short_exits[:, col] if short_exits is not None else None,
                commission_model=self._commission_model,
                open_prices=open_prices,
            )
            fees[:, col] = run.fees
            long_in[:, col], long_out[:, col] = run.long_entries, run.long_exits
            short_in[:, col], short_out[:, col] = run.short_entries, run.short_exits

        # Build from_signals kwargs — use Rust engine for JIT-compiled speed
        pf_kwargs: dict[str, object] = {
            "close": close_2d,
            "price": np.broadcast_to(open_prices.reshape(-1, 1), (n_bars, n_combos)).copy(),
            "entries": long_in,
            "exits": long_out,
            "init_cash": 100_000.0,
            "fees": 0.0,
            "fixed_fees": fees,
            "slippage": slippage_frac,
            "accumulate": False,
            "engine": "rust",
        }

        if short_entries is not None and short_exits is not None:
            pf_kwargs["short_entries"] = short_in
            pf_kwargs["short_exits"] = short_out
        else:
            pf_kwargs["direction"] = "longonly"

        portfolio = vbt.Portfolio.from_signals(**pf_kwargs)

        # Extract equity curves: shape (n_bars, n_combos)
        equity_curves = portfolio.value().values.astype(np.float64)
        if equity_curves.ndim == 1:
            equity_curves = equity_curves.reshape(-1, 1)

        # Extract per-combination trade PnLs and build trade records
        trade_pnls_list: list[NDArray[np.float64]] = []
        trade_records_list: list[NDArray[Any]] = []

        trades_df = portfolio.trades.records_readable

        for col in range(n_combos):
            col_trades = trades_df[trades_df["Column"] == col] if n_combos > 1 else trades_df

            # Only count closed trades
            if "Status" in col_trades.columns:
                col_trades = col_trades[col_trades["Status"] == "Closed"]

            if len(col_trades) == 0:
                trade_pnls_list.append(np.array([], dtype=np.float64))
                trade_records_list.append(np.empty(0, dtype=TRADE_RECORD_DTYPE))
                continue

            # Extract PnL array
            pnls = col_trades["PnL"].values.astype(np.float64)
            trade_pnls_list.append(pnls)

            # Build structured trade records
            n_trades = len(col_trades)
            records = np.empty(n_trades, dtype=TRADE_RECORD_DTYPE)

            # Map column names (vectorbt 1.0 uses "Entry Timestamp" as int index)
            entry_idx_col = "Entry Timestamp" if "Entry Timestamp" in col_trades.columns else "Entry Index"
            exit_idx_col = "Exit Timestamp" if "Exit Timestamp" in col_trades.columns else "Exit Index"
            entry_price_col = "Avg Entry Price" if "Avg Entry Price" in col_trades.columns else "Entry Price"
            exit_price_col = "Avg Exit Price" if "Avg Exit Price" in col_trades.columns else "Exit Price"

            records["entry_bar"] = col_trades[entry_idx_col].values.astype(np.int64)
            records["exit_bar"] = col_trades[exit_idx_col].values.astype(np.int64)
            records["entry_price"] = col_trades[entry_price_col].values.astype(np.float64)
            records["exit_price"] = col_trades[exit_price_col].values.astype(np.float64)
            records["pnl"] = pnls
            records["duration_bars"] = records["exit_bar"] - records["entry_bar"]

            # Compute return_pct: PnL / capital_deployed * 100
            entry_values = col_trades["Size"].values * col_trades[entry_price_col].values
            entry_fees_col = "Entry Fees" if "Entry Fees" in col_trades.columns else None
            entry_fees = col_trades[entry_fees_col].values if entry_fees_col else np.zeros(n_trades)
            capital_deployed = entry_values + entry_fees
            with np.errstate(divide="ignore", invalid="ignore"):
                return_pcts = np.where(
                    capital_deployed > 0,
                    (pnls / capital_deployed) * 100.0,
                    0.0,
                )
            records["return_pct"] = return_pcts.astype(np.float64)

            trade_records_list.append(records)

        return equity_curves, trade_pnls_list, trade_records_list

    def _run_numpy_fallback(
        self,
        close: NDArray[np.float64],
        entries: NDArray[np.float64],
        exits: NDArray[np.float64],
        short_entries: NDArray[np.float64] | None = None,
        short_exits: NDArray[np.float64] | None = None,
        *,
        open_prices: NDArray[np.float64],
    ) -> tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]:
        """Run pure NumPy portfolio simulation.

        Returns
        -------
        tuple[NDArray[np.float64], list[NDArray[np.float64]], list[NDArray[np.float64]]]
            (equity_curves_2d, trade_pnls_list, trade_records_list)
        """
        n_bars = len(close)
        n_combos = entries.shape[1] if entries.ndim > 1 else 1

        if n_combos == 0:
            return np.empty((n_bars, 0), dtype=np.float64), [], []

        equity_curves = np.empty((n_bars, n_combos), dtype=np.float64)
        trade_pnls_list: list[NDArray[np.float64]] = []
        trade_records_list: list[NDArray[np.float64]] = []

        for col in range(n_combos):
            col_s_entries = short_entries[:, col] if short_entries is not None else None
            col_s_exits = short_exits[:, col] if short_exits is not None else None

            eq, pnls, records = simulate_portfolio(
                close,
                entries[:, col],
                exits[:, col],
                slippage_bps=self._slippage_bps,
                commission_rate=self._commission_rate,
                commission_minimum=self._commission_minimum,
                commission_maximum_pct=self._commission_maximum_pct,
                short_entries=col_s_entries,
                short_exits=col_s_exits,
                commission_model=self._commission_model,
                open_prices=open_prices,
            )
            equity_curves[:, col] = eq
            trade_pnls_list.append(pnls)
            trade_records_list.append(records)

        return equity_curves, trade_pnls_list, trade_records_list


# ── SweepEngine (Task 8.3) ────────────────────────────────────────────────────


class SweepEngine:
    """Orchestrates the full parameter sweep pipeline.

    Loads data, validates strategy, constructs grid, runs vectorized backtests,
    computes metrics, ranks candidates, validates top-N on OOS, serializes JSON.
    """

    def __init__(
        self,
        system_config: SystemConfig,
        sweep_config: SweepConfig,
        parquet_store: ParquetStore,
    ) -> None:
        self._system_config = system_config
        self._sweep_config = sweep_config
        self._parquet_store = parquet_store
        self._metrics_calculator = MetricsCalculator()
        self._ranking_engine = RankingEngine(sweep_config)

    def run_sweep(
        self,
        strategy_class: type,
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
        verbose: bool = False,
        parameter_space_override: ParameterSpace | None = None,
    ) -> dict[str, Path]:
        """Execute full sweep pipeline.

        Returns dict of symbol to output JSON path.
        Raises SweepConfigurationError for validation failures.
        Raises SweepExecutionError for non-recoverable runtime errors.

        Parameters
        ----------
        parameter_space_override : ParameterSpace | None
            Pre-built grid to sweep instead of the strategy class's declared
            ``parameter_space``. ``None`` (the default) resolves
            ``strategy_class.parameter_space`` exactly as before, so every
            existing caller is unaffected. The research pipeline supplies this
            to guarantee a reference parameter set lands on the grid. Everything
            downstream — grid construction, source hash, ranking and
            serialization — is untouched.
        """
        start_time = time.perf_counter()
        raw_name = getattr(strategy_class, "name", None)
        strategy_name = raw_name if isinstance(raw_name, str) else getattr(strategy_class, "__name__", "unknown")

        # Validate strategy determinism
        if not verify_strategy_determinism(strategy_class):
            msg = f"Strategy '{strategy_name}' failed determinism verification"
            raise SweepConfigurationError(msg)

        parameter_space = self._resolve_parameter_space(strategy_class, strategy_name, parameter_space_override)

        # Build parameter grid
        max_grid_size = self._sweep_config.selection.max_grid_size
        param_grid = build_param_grid(parameter_space, max_grid_size)

        # Compute source hash
        source_hash = self._compute_source_hash(strategy_class)

        # Load data
        data_dict, availability = self._load_data(symbols, sec_type, bar_size, start_date, end_date)

        if not data_dict:
            msg = "No data available for any requested symbol"
            raise SweepExecutionError(msg)

        # Build adapter
        backtest_cfg = self._system_config.backtest
        cost_cfg = backtest_cfg.transaction_costs.get(
            self._sec_type_to_cost_key(sec_type),
            None,
        )
        slippage_bps = float(backtest_cfg.default_slippage_bps)
        commission_rate = cost_cfg.rate if cost_cfg else 0.005
        commission_minimum = cost_cfg.minimum if cost_cfg else 1.0
        commission_maximum_pct = cost_cfg.maximum_pct if cost_cfg else 0.5

        adapter = VectorbtAdapter(
            commission_model=cost_cfg.model if cost_cfg else "per_share",
            slippage_bps=slippage_bps,
            commission_rate=commission_rate,
            commission_minimum=commission_minimum,
            commission_maximum_pct=commission_maximum_pct,
        )

        # Partition grid into memory-safe batches
        n_indicators = len(parameter_space.indicators)
        output_paths: dict[str, Path] = {}
        symbols_processed = 0
        symbols_skipped = 0

        for symbol, df in data_dict.items():
            try:
                result_path = self._process_symbol(
                    symbol=symbol,
                    df=df,
                    param_grid=param_grid,
                    parameter_space=parameter_space,
                    adapter=adapter,
                    source_hash=source_hash,
                    strategy_name=strategy_name,
                    bar_size=bar_size,
                    sec_type=sec_type,
                    n_indicators=n_indicators,
                    verbose=verbose,
                    start_date=start_date,
                    end_date=end_date,
                )
                output_paths[symbol] = result_path
                symbols_processed += 1
            except Exception as exc:
                logger.error(
                    "[SYSTEM.DATA] Sweep failed for symbol '%s': %s: %s",
                    symbol,
                    type(exc).__name__,
                    exc,
                    extra=_DOMAIN,
                )
                symbols_skipped += 1

        elapsed = time.perf_counter() - start_time
        logger.info(
            "[SYSTEM.DATA] Sweep complete: %d symbols processed, %d skipped, %d combinations, %.1fs elapsed",
            symbols_processed,
            symbols_skipped,
            len(param_grid),
            elapsed,
            extra=_DOMAIN,
        )

        return output_paths

    @staticmethod
    def _resolve_parameter_space(
        strategy_class: type,
        strategy_name: str,
        parameter_space_override: ParameterSpace | None,
    ) -> ParameterSpace:
        """Resolve which parameter space the sweep should grid over.

        Extracted from ``run_sweep()`` so the override branch does not push that
        method past its configured statement budget.

        A caller-supplied ``parameter_space_override`` wins outright. Otherwise
        the strategy class's declared ``parameter_space`` is resolved exactly as
        before, accepting either a ``ParameterSpace`` instance or a plain dict
        (strategy modules declare it as a dict to avoid importing from
        ``src/backtest/``).

        Parameters
        ----------
        strategy_class : type
            The strategy class under sweep.
        strategy_name : str
            Resolved strategy name, used only for log and error context.
        parameter_space_override : ParameterSpace | None
            Caller-supplied grid, or ``None`` to use the declared one.

        Returns
        -------
        ParameterSpace
            The validated parameter space to build the grid from.

        Raises
        ------
        SweepConfigurationError
            The strategy declares no ``parameter_space``, its dict fails
            validation, or it is neither a ``ParameterSpace`` nor a dict.
        """
        if parameter_space_override is not None:
            logger.info(
                "[SYSTEM.DATA] Using caller-supplied parameter space for '%s' "
                "(%d axes, %d indicators); strategy_class.parameter_space ignored",
                strategy_name,
                len(parameter_space_override.parameters),
                len(parameter_space_override.indicators),
                extra=_DOMAIN,
            )
            return parameter_space_override

        raw_space = getattr(strategy_class, "parameter_space", None)
        if raw_space is None:
            msg = f"Strategy '{strategy_name}' has no 'parameter_space' attribute"
            raise SweepConfigurationError(msg)

        if isinstance(raw_space, ParameterSpace):
            return raw_space

        if isinstance(raw_space, dict):
            try:
                return ParameterSpace.model_validate(raw_space)
            except Exception as exc:
                msg = f"Strategy '{strategy_name}' parameter_space dict failed validation: {exc}"
                raise SweepConfigurationError(msg) from exc

        msg = (
            f"Strategy '{strategy_name}' parameter_space must be a ParameterSpace instance "
            f"or a dict, got {type(raw_space).__name__}"
        )
        raise SweepConfigurationError(msg)

    def _process_symbol(  # noqa: PLR0913
        self,
        symbol: str,
        df: pd.DataFrame,
        param_grid: list[dict[str, float]],
        parameter_space: ParameterSpace,
        adapter: VectorbtAdapter,
        source_hash: str,
        strategy_name: str,
        bar_size: str,
        sec_type: str,
        n_indicators: int,
        verbose: bool = False,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> Path:
        """Run sweep for a single symbol: split, execute, rank, OOS validate, write."""
        oos_ratio = self._system_config.backtest.oos_split_ratio
        is_data, oos_data = self._split_temporal(df, oos_ratio)
        bar_duration_minutes = self._bar_size_to_minutes(bar_size)

        # Partition grid for memory safety
        bar_count = len(is_data)
        batches = self._partition_grid(
            param_grid, self._sweep_config.selection.max_memory_mb, 1, bar_count, n_indicators
        )

        # Run IS sweep across all batches
        all_is_metrics: list[dict[str, float]] = []
        all_is_pnls: list[NDArray[np.float64]] = []
        all_is_records: list[NDArray[np.float64]] = []

        price_data = self._df_to_price_dict(is_data)

        for batch in batches:
            equity_curves, trade_pnls_list, trade_records_list = adapter.execute_vectorized(
                price_data,
                batch,
                parameter_space.indicators,
                parameter_space.entry_rule,
                parameter_space.exit_rule,
                short_entry_rule=parameter_space.short_entry_rule,
                short_exit_rule=parameter_space.short_exit_rule,
            )
            for col in range(equity_curves.shape[1]):
                pnls = trade_pnls_list[col] if col < len(trade_pnls_list) else None
                records = trade_records_list[col] if col < len(trade_records_list) else None
                metrics = self._metrics_calculator.compute_all(
                    equity_curves[:, col],
                    pnls,
                    records,
                    bar_duration_minutes,
                    close=price_data["close"],
                )
                all_is_metrics.append(metrics)
                all_is_pnls.append(pnls if pnls is not None else np.array([], dtype=np.float64))
                all_is_records.append(records if records is not None else np.empty(0, dtype=np.float64))

        # Prune candidates
        pruned_indices = self._prune_candidates(all_is_metrics)

        # ── Pruning summary log (always emitted) ──
        total_candidates = len(all_is_metrics)
        total_pruned = total_candidates - len(pruned_indices)
        survival_pct = (len(pruned_indices) / total_candidates * 100.0) if total_candidates > 0 else 0.0
        logger.info(
            "[SYSTEM.DATA] Pruning summary for %s: "
            "total_evaluated=%d, pruned=%d (min_trades=%d, min_sharpe=%.2f), "
            "survived=%d (%.1f%%)",
            symbol,
            total_candidates,
            total_pruned,
            self._sweep_config.pruning.min_trades,
            self._sweep_config.pruning.min_sharpe,
            len(pruned_indices),
            survival_pct,
            extra=_DOMAIN,
        )

        # ── Verbose: export full grid CSV ──
        if verbose:
            self._write_full_grid_csv(
                param_grid=param_grid,
                all_is_metrics=all_is_metrics,
                strategy_name=strategy_name,
                symbol=symbol,
                bar_size=bar_size,
                sec_type=sec_type,
            )

        # Rank remaining candidates
        pruned_metrics = [all_is_metrics[i] for i in pruned_indices]
        if not pruned_metrics:
            # All pruned — write empty result
            return self._write_results(
                results=[],
                source_hash=source_hash,
                strategy_name=strategy_name,
                symbol=symbol,
                bar_size=bar_size,
                sec_type=sec_type,
                total_combinations=len(param_grid),
                grid_batches=len(batches),
                start_date=start_date,
                end_date=end_date,
            )

        ranked = self._ranking_engine.rank(pruned_metrics)

        # Select top-N
        top_n = self._sweep_config.selection.top_n
        top_ranked = ranked[:top_n]

        # Map back to original grid indices
        top_original_indices = [pruned_indices[idx] for idx, _ in top_ranked]
        top_scores = [score for _, score in top_ranked]

        # Run OOS validation on top candidates
        oos_price_data = self._df_to_price_dict(oos_data)
        results: list[PerformanceProfile] = []

        for rank_pos, (orig_idx, score) in enumerate(zip(top_original_indices, top_scores, strict=True)):
            oos_params = [param_grid[orig_idx]]
            oos_equity, oos_pnls_list, oos_records_list = adapter.execute_vectorized(
                oos_price_data,
                oos_params,
                parameter_space.indicators,
                parameter_space.entry_rule,
                parameter_space.exit_rule,
                short_entry_rule=parameter_space.short_entry_rule,
                short_exit_rule=parameter_space.short_exit_rule,
            )
            oos_pnls = oos_pnls_list[0] if oos_pnls_list else None
            oos_records = oos_records_list[0] if oos_records_list else None
            oos_metrics = self._metrics_calculator.compute_all(
                oos_equity[:, 0],
                oos_pnls,
                oos_records,
                bar_duration_minutes,
                close=oos_price_data["close"],
            )

            is_m = all_is_metrics[orig_idx]
            results.append(
                PerformanceProfile(
                    rank=rank_pos + 1,
                    parameters=param_grid[orig_idx],
                    is_metrics=MetricsProfile(**self._sanitize_metrics(is_m)),
                    oos_metrics=MetricsProfile(**self._sanitize_metrics(oos_metrics)),
                    composite_score=score,
                )
            )

        # Log stats summary for the top-ranked candidate
        if results:
            top = results[0]
            is_title = f"{symbol} | {bar_size} | IS (Rank #1, score={top.composite_score:.4f})"
            oos_title = f"{symbol} | {bar_size} | OOS (Rank #1)"
            is_dict = all_is_metrics[top_original_indices[0]]
            logger.info(
                "[SYSTEM.DATA] Top candidate stats:\n%s\n%s",
                format_stats(is_dict, is_title),
                format_stats(
                    self._metrics_calculator.compute_all(
                        oos_equity[:, 0],
                        oos_pnls_list[0] if oos_pnls_list else None,
                        oos_records_list[0] if oos_records_list else None,
                        bar_duration_minutes,
                        close=oos_price_data["close"],
                    )
                    if len(results) == 1
                    else oos_metrics,
                    oos_title,
                ),
                extra=_DOMAIN,
            )

        return self._write_results(
            results=results,
            source_hash=source_hash,
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            total_combinations=len(param_grid),
            grid_batches=len(batches),
            start_date=start_date,
            end_date=end_date,
        )

    @staticmethod
    def _sanitize_metrics(metrics: dict[str, float]) -> dict[str, float | None]:
        """Convert NaN values to None for MetricsProfile fields.

        All MetricsProfile fields are float|None. NaN values from the calculator
        are converted to None for clean JSON serialization (JSON null, not NaN).
        """
        result: dict[str, float | None] = {}
        for key, value in metrics.items():
            if isinstance(value, float) and isnan(value):
                result[key] = None
            else:
                result[key] = value
        return result

    def _load_data(
        self,
        symbols: list[str],
        sec_type: str,
        bar_size: str,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> tuple[dict[str, pd.DataFrame], DataAvailabilityReport]:
        """Load OHLCV data for all symbols from ParquetStore."""
        data_dict: dict[str, pd.DataFrame] = {}
        fully_available: list[str] = []
        partially_available: dict[str, str] = {}
        missing: list[str] = []

        for symbol in symbols:
            df = self._parquet_store.read(symbol, sec_type, bar_size)
            if df is None:
                missing.append(symbol)
                logger.warning(
                    "[SYSTEM.DATA] No data found for %s/%s/%s",
                    symbol,
                    sec_type,
                    bar_size,
                    extra=_DOMAIN,
                )
                continue

            # Validate UTC DatetimeIndex
            if not isinstance(df.index, pd.DatetimeIndex):
                missing.append(symbol)
                logger.warning(
                    "[SYSTEM.DATA] Invalid index type for %s: %s",
                    symbol,
                    type(df.index).__name__,
                    extra=_DOMAIN,
                )
                continue

            # Apply date range filter
            if start_date is not None:
                start_ts = (
                    pd.Timestamp(start_date).tz_localize(UTC)
                    if pd.Timestamp(start_date).tzinfo is None
                    else pd.Timestamp(start_date)
                )
                df = df[df.index >= start_ts]
            if end_date is not None:
                end_ts = (
                    pd.Timestamp(end_date).tz_localize(UTC)
                    if pd.Timestamp(end_date).tzinfo is None
                    else pd.Timestamp(end_date)
                )
                df = df[df.index <= end_ts]

            if len(df) == 0:
                partially_available[symbol] = "no data in requested date range"
                continue

            # Check coverage
            if start_date is not None or end_date is not None:
                partially_available[symbol] = f"{len(df)} bars available"
            else:
                fully_available.append(symbol)

            data_dict[symbol] = df

        report = DataAvailabilityReport(
            fully_available=fully_available,
            partially_available=partially_available,
            missing=missing,
        )
        return data_dict, report

    def _split_temporal(self, data: pd.DataFrame, oos_ratio: float) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Split data chronologically: IS = first (1-R) fraction, OOS = rest."""
        n = len(data)
        split_idx = floor(n * (1.0 - oos_ratio))
        return data.iloc[:split_idx], data.iloc[split_idx:]

    def _estimate_memory_mb(
        self,
        grid_size: int,
        symbol_count: int,  # noqa: ARG002
        bar_count: int,
        n_indicators: int,
    ) -> float:
        """Estimate memory usage with 3x safety multiplier.

        Formula: (5 + n_indicators + 3) * grid * bars * 8 * 3 / (1024*1024)
        """
        arrays_per_combo = 5 + n_indicators + 3  # OHLCV + indicators + signals/equity
        bytes_total = arrays_per_combo * grid_size * bar_count * 8 * 3
        return bytes_total / (1024 * 1024)

    def _partition_grid(
        self,
        param_grid: list[dict[str, float]],
        max_memory_mb: int,
        symbol_count: int,
        bar_count: int,
        n_indicators: int,
    ) -> list[list[dict[str, float]]]:
        """Partition grid into batches fitting within memory budget."""
        if not param_grid:
            return []

        total_memory = self._estimate_memory_mb(len(param_grid), symbol_count, bar_count, n_indicators)
        if total_memory <= max_memory_mb:
            return [param_grid]

        # Determine batch size that fits budget
        single_combo_mb = self._estimate_memory_mb(1, symbol_count, bar_count, n_indicators)
        if single_combo_mb <= 0:
            return [param_grid]

        batch_size = max(1, int(max_memory_mb / single_combo_mb))
        batches: list[list[dict[str, float]]] = [
            param_grid[i : i + batch_size] for i in range(0, len(param_grid), batch_size)
        ]

        return batches

    def _prune_candidates(self, metrics_list: list[dict[str, float]]) -> list[int]:
        """Prune candidates below minimum trade count or sharpe threshold.

        Uses num_trades directly for trade-count filtering (clearer intent than
        inferring zero trades from win_rate NaN). Sharpe filter skips NaN values
        (insufficient data — not penalized).
        """
        min_trades = self._sweep_config.pruning.min_trades
        min_sharpe = self._sweep_config.pruning.min_sharpe

        surviving: list[int] = []
        for i, m in enumerate(metrics_list):
            num_t = m.get("num_trades", 0.0)
            sharpe = m.get("sharpe", float("nan"))

            # Explicit trade count check (num_trades is 0 or NaN when no trades)
            if isnan(num_t) or num_t < min_trades:
                continue
            if not isnan(sharpe) and sharpe < min_sharpe:
                continue
            surviving.append(i)

        return surviving

    def _write_results(  # noqa: PLR0913
        self,
        results: list[PerformanceProfile],
        source_hash: str,
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
        total_combinations: int,
        grid_batches: int,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> Path:
        """Serialize results to JSON file."""
        output_dir = Path("research") / "optimized_params" / f"{strategy_name}_{sec_type}" / bar_size
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{symbol}.json"

        metadata = SweepMetadata(
            strategy_name=strategy_name,
            symbol=symbol,
            bar_size=bar_size,
            sec_type=sec_type,
            source_hash=source_hash,
            timestamp=datetime.now(tz=UTC).isoformat(),
            oos_split_ratio=self._system_config.backtest.oos_split_ratio,
            total_combinations=total_combinations,
            grid_batches=grid_batches,
            data_start_date=start_date.isoformat() if start_date is not None else None,
            data_end_date=end_date.isoformat() if end_date is not None else None,
            fill_rules=SWEEP_FILL_RULES,
        )

        output = SweepOutput(metadata=metadata, results=results)
        output_path.write_text(output.model_dump_json(indent=2), encoding="utf-8")

        logger.info(
            "[SYSTEM.DATA] Wrote sweep results: %s (%d candidates)",
            output_path,
            len(results),
            extra=_DOMAIN,
        )
        return output_path

    def _write_full_grid_csv(
        self,
        param_grid: list[dict[str, float]],
        all_is_metrics: list[dict[str, float]],
        strategy_name: str,
        symbol: str,
        bar_size: str,
        sec_type: str,
    ) -> Path:
        """Serialize the full parameter grid with IS metrics to a CSV file.

        Schema: one row per parameter combination, columns are all parameter
        names followed by all computed metric values.

        Path: research/optimized_params/{strategy}_{sec_type}/{bar_size}/{symbol}_full_grid.csv
        """
        import csv

        output_dir = Path("research") / "optimized_params" / f"{strategy_name}_{sec_type}" / bar_size
        output_dir.mkdir(parents=True, exist_ok=True)
        csv_path = output_dir / f"{symbol}_full_grid.csv"

        # Build column headers: parameter names + metric names
        param_names = list(param_grid[0].keys()) if param_grid else []
        metric_names = [
            "sharpe",
            "sortino",
            "max_drawdown",
            "calmar",
            "win_rate",
            "profit_factor",
            "total_return",
            "cagr",
            "num_trades",
            "expectancy",
            "best_trade_pct",
            "worst_trade_pct",
            "max_drawdown_duration",
            "avg_drawdown",
            "return_volatility",
            "time_in_market_pct",
        ]
        headers = param_names + [f"is_{m}" for m in metric_names]

        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)

            for i, params in enumerate(param_grid):
                row: list[str] = [str(params[name]) for name in param_names]
                if i < len(all_is_metrics):
                    metrics = all_is_metrics[i]
                    for m in metric_names:
                        val = metrics.get(m, float("nan"))
                        row.append("" if val is None or (isinstance(val, float) and np.isnan(val)) else f"{val:.6f}")
                else:
                    row.extend([""] * len(metric_names))
                writer.writerow(row)

        logger.info(
            "[SYSTEM.DATA] Verbose: wrote full grid CSV (%d rows) → %s",
            len(param_grid),
            csv_path,
            extra=_DOMAIN,
        )
        return csv_path

    def _df_to_price_dict(self, df: pd.DataFrame) -> dict[str, NDArray[np.float64]]:
        """Convert DataFrame to dict of numpy arrays for the adapter."""
        return {
            "open": df["open"].to_numpy(dtype=np.float64),
            "high": df["high"].to_numpy(dtype=np.float64),
            "low": df["low"].to_numpy(dtype=np.float64),
            "close": df["close"].to_numpy(dtype=np.float64),
            "volume": df["volume"].to_numpy(dtype=np.float64),
        }

    @staticmethod
    def _compute_source_hash(strategy_class: type) -> str:
        """Compute SHA-256 hash of strategy source file."""
        import inspect

        try:
            source_file = inspect.getfile(strategy_class)
            content = Path(source_file).read_bytes()
            return hashlib.sha256(content).hexdigest()
        except (TypeError, OSError):
            return hashlib.sha256(strategy_class.__name__.encode()).hexdigest()

    @staticmethod
    def _bar_size_to_minutes(bar_size: str) -> float:
        """Convert IBKR bar size string to minutes.

        Examples: "5 mins" → 5.0, "1 hour" → 60.0, "1 day" → 390.0 (6.5h RTH)
        """
        mapping: dict[str, float] = {
            "1 sec": 1.0 / 60.0,
            "5 secs": 5.0 / 60.0,
            "10 secs": 10.0 / 60.0,
            "15 secs": 15.0 / 60.0,
            "30 secs": 0.5,
            "1 min": 1.0,
            "2 mins": 2.0,
            "3 mins": 3.0,
            "5 mins": 5.0,
            "10 mins": 10.0,
            "15 mins": 15.0,
            "20 mins": 20.0,
            "30 mins": 30.0,
            "1 hour": 60.0,
            "2 hours": 120.0,
            "3 hours": 180.0,
            "4 hours": 240.0,
            "8 hours": 480.0,
            "1 day": 390.0,
            "1 week": 1950.0,
            "1 month": 8190.0,
        }
        return mapping.get(bar_size, 5.0)

    @staticmethod
    def _sec_type_to_cost_key(sec_type: str) -> str:
        """Map IBKR sec_type to transaction_costs config key."""
        mapping = {"STK": "equities", "FUT": "futures", "OPT": "options", "CASH": "fx"}
        return mapping.get(sec_type, "equities")
