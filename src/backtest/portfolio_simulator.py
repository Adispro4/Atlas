"""RealTest-style portfolio simulator — bar-by-bar simulation with ranking.

Single-pass, bar-by-bar, portfolio-level simulation engine that reads OHLCV data
from ``ParquetStore``, evaluates config-driven strategies (``SimulationConfig``),
and produces trade-by-trade output compatible with downstream analysis tools
(Monte Carlo 9.3, MAE/MFE 9.5, reporting 3.5, metrics).

**Fill rules** (version ``SIMULATION_FILL_RULES``). A daily bar hides the path of
the price, so where it leaves a doubt the worse outcome is assumed.

- A signal is read on a close. Size, stop-loss and target come from that bar.
  Sizes are whole shares.
- ``NEXT_OPEN`` buys at the next open, ``LIMIT`` places a limit order for the
  next bar only, ``SAME_CLOSE`` assumes an order at the close of the signal.
- ``STOP`` places a stop entry for the next bar only, filled by
  ``src.core.entry_fills``. Its level is read on the signal bar. Size and cash
  are fixed at the price limit, without one at the level. Stop-loss and target
  are measured from the level, and without both on their side of the order there
  is no order.
- A stop-loss fills at the open when the bar opens beyond it, else at its price.
  A target and a limit entry fill at a better open, else only when the price
  goes beyond them by the slippage setting. A stop-loss goes before a target.
- Entries that fill at the open come first, then those later in the day.
- The entry bar counts. After a limit entry during the day, a target fills only
  if the close reaches it. ``same_bar_exit="bar_direction"`` reads the order of
  high and low after a triggered stop entry from the direction of the bar.
- An exit rule sells at the next open, under ``SAME_CLOSE`` at the close.
- Nothing trades on a day without a bar. A position whose data ends before the
  run does closes at its last close less ``backtest.end_of_data_haircut_pct``.
- Short positions pay ``backtest.short_borrow_pct`` a year by calendar days.

**Equity of a strategy**: its share of the start capital (start capital divided
by the number of strategies) plus its own profit, open positions valued at the
close. The curves of all strategies add up to the portfolio's.

**Import boundary** — ALLOWED: numpy, pandas, pydantic, logging, sqlite3, uuid,
pathlib, datetime, math, json, typing, dataclasses, src.core.*, src.indicators.*,
src.backtest.daily_fills, src.backtest.sizing_rules, src.backtest.metrics, src.backtest._numpy_fallback,
src.backtest.trade_analysis, src.data.historical.parquet_store.

**FORBIDDEN**: src.gateway, src.execution, src.dashboard, src.notifications.

Additive — does NOT replace vectorbt or Zipline. Three simulation paths coexist:
- Vectorbt → fast screening, parameter sweeps
- Zipline → event-driven portfolio simulation with shared capital
- Portfolio Simulator → RealTest-style bar-by-bar with ranking, config-driven

Feature 9.7.
"""

from __future__ import annotations

import json
import logging
import math
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Self

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator

from src.backtest._numpy_fallback import TRADE_RECORD_DTYPE
from src.backtest.daily_fills import CommissionRule, DayBar, FillRule
from src.backtest.sizing_rules import SizingRuleConfig
from src.core.errors import SimulationError
from src.core.precision import to_execution_decimal
from src.core.ranking import (
    compute_composite_score,
    momentum_score,
    strength_score,
    vol_adj_return_score,
)
from src.indicators import core
from src.indicators.adapter import DataFrameAdapter


if TYPE_CHECKING:
    from collections.abc import Callable

    from numpy.typing import NDArray

    from src.core.config import SystemConfig
    from src.core.entry_fills import EntryMoment
    from src.data.historical.parquet_store import ParquetStore


logger = logging.getLogger(__name__)


# ── Module-level constants ────────────────────────────────────────────────────

SIMULATION_FILL_RULES = 2
"""Version of the fill rules, saved with each run. Runs saved without it used version 1."""

_LEVEL_DECIMALS = 8
"""Decimals of a stop entry level and its limit, so that float noise does not move them past a price."""

_MULTI_OUTPUT_INDICATORS: frozenset[str] = frozenset({"macd", "bollinger_bands", "stochastic"})
"""Indicators that return a tuple of arrays instead of a single array."""

INDICATOR_DISPATCH: dict[str, Callable[..., Any]] = {
    "sma": core.sma,
    "ema": core.ema,
    "rsi": core.rsi,
    "macd": core.macd,
    "bollinger_bands": core.bollinger_bands,
    "atr": core.atr,
    "adx": core.adx,
    "stochastic": core.stochastic,
    "vwap": core.vwap,
    "obv": core.obv,
    "highest": core.highest,
    "lowest": core.lowest,
}
"""Maps indicator name strings to ``src/indicators/core.py`` functions.

Serves as the indicator allowlist (Req 2 AC-7).
"""

MULTI_OUTPUT_SELECTORS: dict[str, dict[str, int]] = {
    "macd": {"macd_line": 0, "signal_line": 1, "histogram": 2},
    "bollinger_bands": {"upper": 0, "middle": 1, "lower": 2},
    "stochastic": {"percent_k": 0, "percent_d": 1},
}
"""Resolves output_selector string to tuple index for multi-output indicators."""

INDICATOR_INPUT_COLUMNS: dict[str, list[str]] = {
    "sma": ["close"],
    "ema": ["close"],
    "rsi": ["close"],
    "macd": ["close"],
    "bollinger_bands": ["close"],
    "atr": ["high", "low", "close"],
    "adx": ["high", "low", "close"],
    "stochastic": ["high", "low", "close"],
    "vwap": ["close", "volume"],
    "obv": ["close", "volume"],
    "highest": ["close"],
    "lowest": ["close"],
}
"""Each indicator function's fixed set of required OHLCV columns.

For single-column indicators (sma, ema, rsi, macd, bollinger_bands, highest,
lowest),
``IndicatorRef.column`` overrides which OHLCV column is used as the
primary input (default: ``"close"``).  For multi-column indicators
(atr, adx, stochastic, vwap, obv), the column inputs are fixed by
the function signature.
"""


# ── Pydantic data models ─────────────────────────────────────────────────────


class IndicatorRef(BaseModel):
    """Reference to an indicator function for use as a condition operand.

    Attributes:
        indicator: Name of the indicator function (must be in INDICATOR_DISPATCH).
        column: Primary OHLCV input column (default: ``"close"``).  Only used
            for single-column indicators (sma, ema, rsi, macd, bollinger_bands,
            highest, lowest).
            Multi-column indicators (atr, adx, stochastic, vwap, obv) use
            fixed column sets per their function signatures.
        params: Numeric parameters passed to the indicator function (e.g. period=14).
        output_selector: Required for multi-output indicators (macd,
            bollinger_bands, stochastic).  Selects which output array to use.
    """

    model_config = {"frozen": True, "strict": True}

    indicator: str
    column: str = "close"
    params: dict[str, int | float] = Field(default_factory=dict)
    output_selector: str | None = None


class IndicatorCondition(BaseModel):
    """A single entry or exit condition using the named-operand model.

    The ``left`` operand is always an indicator reference.
    The ``right`` operand is either an indicator reference (for cross rules)
    or a numeric constant (for threshold rules).
    """

    model_config = {"frozen": True, "strict": True}

    left: IndicatorRef
    right: IndicatorRef | float
    rule: Literal["cross_above", "cross_below", "threshold_above", "threshold_below"]


class ExitStopConfig(BaseModel):
    """Stop-loss configuration.

    Modes:
    - ``"atr"``: stop = entry +/- ATR * multiplier (sign depends on direction)
    - ``"pct"``: stop = entry * (1 -/+ pct/100) (sign depends on direction)
    - ``"fixed"``: stop = entry -/+ offset (sign depends on direction)
    - ``"absolute"``: stop = price (fixed price level)

    Only the field matching the selected mode is required; others are ignored.
    A model validator enforces that the active mode's field is set.
    """

    model_config = {"frozen": True, "strict": True}

    mode: Literal["atr", "pct", "fixed", "absolute"]
    multiplier: float | None = Field(default=2.0, gt=0.0)
    pct: float | None = Field(default=None, gt=0.0)
    offset: float | None = Field(default=None, gt=0.0)
    price: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_active_mode_field(self) -> Self:
        """Enforce that the active mode's required field is set."""
        field_map: dict[str, str] = {
            "atr": "multiplier",
            "pct": "pct",
            "fixed": "offset",
            "absolute": "price",
        }
        required_field = field_map[self.mode]
        if getattr(self, required_field) is None:
            msg = f"mode={self.mode!r} requires {required_field} to be set (got None)"
            raise ValueError(msg)
        return self


class ExitLimitConfig(BaseModel):
    """Profit-target configuration.  Same modes as ``ExitStopConfig``."""

    model_config = {"frozen": True, "strict": True}

    mode: Literal["atr", "pct", "fixed", "absolute"]
    multiplier: float | None = Field(default=3.0, gt=0.0)
    pct: float | None = Field(default=None, gt=0.0)
    offset: float | None = Field(default=None, gt=0.0)
    price: float | None = Field(default=None, gt=0.0)

    @model_validator(mode="after")
    def _validate_active_mode_field(self) -> Self:
        """Enforce that the active mode's required field is set."""
        field_map: dict[str, str] = {
            "atr": "multiplier",
            "pct": "pct",
            "fixed": "offset",
            "absolute": "price",
        }
        required_field = field_map[self.mode]
        if getattr(self, required_field) is None:
            msg = f"mode={self.mode!r} requires {required_field} to be set (got None)"
            raise ValueError(msg)
        return self


class RankingConfig(BaseModel):
    """Ranking expression for entry candidate prioritisation.

    Maps to ``src/core/ranking.py`` scoring functions.
    """

    model_config = {"frozen": True, "strict": True}

    score: Literal["momentum", "strength", "vol_adj_return", "composite"] = "momentum"
    period: int = Field(default=14, ge=1)
    weights: dict[str, float] = Field(default_factory=dict)
    lookback_periods: dict[str, int] = Field(default_factory=dict)


class LimitPriceConfig(BaseModel):
    """Limit price for LIMIT fill model entries."""

    model_config = {"frozen": True, "strict": True}

    mode: Literal["fixed", "offset_pct"]
    price: float | None = None
    offset_pct: float | None = None


class StopPriceConfig(BaseModel):
    """The level of a ``STOP`` entry, read on the signal bar.

    ``offset_pct`` and ``atr`` put it beyond the close: above for a long entry,
    below for a short one. ``indicator`` takes the value of the indicator.
    """

    model_config = {"frozen": True, "strict": True}

    mode: Literal["offset_pct", "atr", "indicator"]
    offset_pct: float | None = Field(default=None, ge=0.0)
    multiplier: float | None = Field(default=None, ge=0.0)
    indicator: IndicatorRef | None = None

    @model_validator(mode="after")
    def _validate_active_mode_field(self) -> Self:
        """Enforce that the active mode's required field is set."""
        field_map: dict[str, str] = {"offset_pct": "offset_pct", "atr": "multiplier", "indicator": "indicator"}
        required_field = field_map[self.mode]
        if getattr(self, required_field) is None:
            msg = f"mode={self.mode!r} requires {required_field} to be set (got None)"
            raise ValueError(msg)
        return self


class SimulationConfig(BaseModel):
    """Complete strategy definition as a configuration object.

    Pydantic ``strict=True`` validates all fields at instantiation.
    Serializable to/from JSON via ``model_dump_json()`` / ``model_validate_json()``.
    """

    model_config = {"frozen": True, "strict": True}

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$", min_length=1, max_length=64)
    direction: Literal["long", "short", "both"] = "long"
    entry_setup: list[IndicatorCondition] = Field(min_length=1)
    entry_rank: RankingConfig = Field(default_factory=RankingConfig)
    quantity: SizingRuleConfig | None = None
    exit_rule: list[IndicatorCondition] | None = None
    exit_stop: ExitStopConfig | None = None
    exit_limit: ExitLimitConfig | None = None
    fill_model: Literal["NEXT_OPEN", "SAME_CLOSE", "LIMIT", "STOP"] = "NEXT_OPEN"
    limit_price: LimitPriceConfig | None = None
    stop_price: StopPriceConfig | None = None
    stop_limit_pct: float | None = Field(default=2.0, gt=0.0)
    """How far beyond its level a stop entry may pay. ``None``: any price."""
    same_bar_exit: Literal["worst_case", "bar_direction"] = "worst_case"
    atr_period: int = Field(default=14, ge=1)

    @model_validator(mode="after")
    def _validate_indicator_names(self) -> Self:
        """Verify all indicator names in entry_setup and exit_rule are in INDICATOR_DISPATCH (Req 2 AC-7)."""
        all_conditions = list(self.entry_setup)
        if self.exit_rule is not None:
            all_conditions.extend(self.exit_rule)

        for cond in all_conditions:
            _check_indicator_name(cond.left.indicator)
            if isinstance(cond.right, IndicatorRef):
                _check_indicator_name(cond.right.indicator)
        return self

    @model_validator(mode="after")
    def _validate_multi_output_selectors(self) -> Self:
        """Verify multi-output indicators have output_selector set (Req 2 AC-8)."""
        all_conditions = list(self.entry_setup)
        if self.exit_rule is not None:
            all_conditions.extend(self.exit_rule)

        for cond in all_conditions:
            _check_multi_output_selector(cond.left)
            if isinstance(cond.right, IndicatorRef):
                _check_multi_output_selector(cond.right)
        return self

    @model_validator(mode="after")
    def _validate_limit_fill_model(self) -> Self:
        """Verify LIMIT fill_model has limit_price defined (Req 7 AC-1)."""
        if self.fill_model == "LIMIT" and self.limit_price is None:
            msg = "fill_model='LIMIT' requires limit_price to be defined"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _validate_stop_fill_model(self) -> Self:
        """Verify a STOP fill_model has a usable stop_price."""
        if self.fill_model == "STOP" and self.stop_price is None:
            msg = "fill_model='STOP' requires stop_price to be defined"
            raise ValueError(msg)
        if self.fill_model == "STOP" and self.direction == "both":
            msg = "fill_model='STOP' has one level, so direction='both' is not possible. Use two strategies"
            raise ValueError(msg)
        if (
            self.stop_price is not None
            and self.stop_price.mode == "indicator"
            and self.stop_price.indicator is not None
        ):
            _check_indicator_name(self.stop_price.indicator.indicator)
            _check_multi_output_selector(self.stop_price.indicator)
        return self

    @model_validator(mode="after")
    def _validate_cross_rule_operands(self) -> Self:
        """Verify cross rules have IndicatorRef right, threshold rules have float right."""
        all_conditions = list(self.entry_setup)
        if self.exit_rule is not None:
            all_conditions.extend(self.exit_rule)

        for cond in all_conditions:
            if cond.rule in ("cross_above", "cross_below"):
                if not isinstance(cond.right, IndicatorRef):
                    msg = (
                        f"rule={cond.rule!r} requires right operand to be an "
                        f"IndicatorRef, got {type(cond.right).__name__}"
                    )
                    raise ValueError(msg)
            elif cond.rule in ("threshold_above", "threshold_below") and not isinstance(cond.right, int | float):
                msg = (
                    f"rule={cond.rule!r} requires right operand to be a "
                    f"numeric constant, got {type(cond.right).__name__}"
                )
                raise ValueError(msg)
        return self


# ── Validator helpers (module-level, not methods) ─────────────────────────────


def _check_indicator_name(name: str) -> None:
    """Raise ``ValueError`` if the indicator name is not in INDICATOR_DISPATCH."""
    if name not in INDICATOR_DISPATCH:
        msg = f"Unrecognized indicator function {name!r}. Allowed: {sorted(INDICATOR_DISPATCH.keys())}"
        raise ValueError(msg)


def _check_multi_output_selector(ref: IndicatorRef) -> None:
    """Raise ``ValueError`` if a multi-output indicator lacks an output_selector."""
    if ref.indicator in _MULTI_OUTPUT_INDICATORS and ref.output_selector is None:
        valid = sorted(MULTI_OUTPUT_SELECTORS[ref.indicator].keys())
        msg = (
            f"Indicator {ref.indicator!r} is multi-output and requires "
            f"output_selector to be set. Valid selectors: {valid}"
        )
        raise ValueError(msg)


# ── OpenPosition dataclass ────────────────────────────────────────────────────


@dataclass
class OpenPosition:
    """Tracks a single open position during simulation.

    Mutable — fields updated as the position evolves.
    Dict-based lookup by ``(strategy_name, symbol)`` tuple key.
    """

    strategy_name: str
    symbol: str
    side: str  # "LONG" | "SHORT"
    quantity: float
    entry_price: float  # after slippage
    entry_bar: int  # index into common DatetimeIndex
    stop_price: float | None
    target_price: float | None
    ranking_score: float
    sizing_rule: str  # rule_type name
    capital_at_entry: float
    fill_model: str
    entry_commission: float
    entered: EntryMoment = "open"
    """When the entry filled, on the bar of the entry. ``open`` on every later bar."""
    entry_slipped: bool = True
    """Whether slippage was added to the entry price."""
    same_bar_exit: str = "worst_case"
    """``SimulationConfig.same_bar_exit`` of the strategy."""
    exit_pending: bool = False
    """Whether the exit rule was met, so the position is sold at the next open."""
    borrow_cost: float = 0.0
    """Paid so far for borrowing the shares of a short position."""


@dataclass(frozen=True)
class _Order:
    """An entry decided on the close of a bar, with everything known on that bar."""

    strategy: SimulationConfig
    symbol: str
    side: str
    score: float
    quantity: float
    limit: float | None
    reserved: float
    stop_price: float | None
    target_price: float | None
    entry_stop: float | None = None
    """The level of a stop entry, ``None`` for any other order."""


# ── SimulationTradeRecord NumPy Dtype ─────────────────────────────────────────


SIMULATION_TRADE_DTYPE = np.dtype(
    [
        ("strategy_name", "U64"),
        ("symbol", "U16"),
        ("side", "U5"),
        ("entry_bar", np.int64),
        ("exit_bar", np.int64),
        ("entry_price", np.float64),
        ("exit_price", np.float64),
        ("quantity", np.float64),
        ("pnl", np.float64),
        ("return_pct", np.float64),
        ("duration_bars", np.int64),
        ("ranking_score", np.float64),
        ("sizing_rule", "U20"),
        ("capital_at_entry", np.float64),
        ("fill_model", "U10"),
        ("exit_type", "U12"),
        ("commission", np.float64),
        ("slippage_cost", np.float64),
    ]
)
"""Rich structured dtype for per-trade output.  18 fields."""


# ── Converter functions ───────────────────────────────────────────────────────


def to_trade_records(sim_trades: NDArray[Any]) -> NDArray[Any]:
    """Convert ``SIMULATION_TRADE_DTYPE`` array to ``TRADE_RECORD_DTYPE``.

    Extracts the 7 fields required by downstream consumers:
    ``entry_bar``, ``exit_bar``, ``entry_price``, ``exit_price``,
    ``pnl``, ``return_pct``, ``duration_bars``.

    Returns an empty array of ``TRADE_RECORD_DTYPE`` when given zero trades.
    """
    if len(sim_trades) == 0:
        return np.empty(0, dtype=TRADE_RECORD_DTYPE)

    result = np.empty(len(sim_trades), dtype=TRADE_RECORD_DTYPE)
    for field_name in TRADE_RECORD_DTYPE.names:
        result[field_name] = sim_trades[field_name]
    return result


def to_trade_pnls(sim_trades: NDArray[Any]) -> NDArray[np.float64]:
    """Extract 1-D trade PnL array for ``MonteCarloSimulator.run()``.

    Returns an empty float64 array when given zero trades.
    """
    if len(sim_trades) == 0:
        return np.empty(0, dtype=np.float64)
    return np.array(sim_trades["pnl"], dtype=np.float64)


def to_trade_analysis_input(
    sim_trades: NDArray[Any],
    close_prices: NDArray[np.float64],
) -> tuple[NDArray[Any], list[str], NDArray[np.float64]]:
    """Return ``(TRADE_RECORD_DTYPE array, sides list, close_prices)`` for ``adapt_from_numpy()``.

    The sides list is extracted from the ``'side'`` field of each trade record.
    ``close_prices`` is passed through unchanged for MAE/MFE excursion computation.

    Returns empty/zero-length structures when given zero trades.

    .. warning:: Parameter order mismatch with ``adapt_from_numpy()``

       This function returns ``(records, sides, close_prices)`` but
       ``adapt_from_numpy()`` expects ``(records, close_prices, sides)``.
       Positions 1 and 2 are swapped.  Unpack explicitly::

           records, sides, close = to_trade_analysis_input(sim_trades, close_arr)
           results = adapt_from_numpy(records, close, sides)  # note: swap positions 1 and 2
    """
    records = to_trade_records(sim_trades)
    if len(sim_trades) == 0:
        return records, [], close_prices

    sides: list[str] = [str(s) for s in sim_trades["side"]]
    return records, sides, close_prices


# ── SimulationResult model ────────────────────────────────────────────────────


class SimulationResult(BaseModel):
    """Frozen output of a simulation run."""

    model_config = {"frozen": True}

    run_id: str
    label: str | None
    strategies: list[SimulationConfig]
    symbols: list[str]
    bar_size: str
    sec_type: str
    start_date: str | None
    end_date: str | None
    initial_capital: float
    final_equity: float
    num_bars: int
    num_trades: int
    equity_curve: list[float]
    metrics: dict[str, float]
    per_strategy_metrics: dict[str, dict[str, float]]
    trade_records_list: list[dict[str, object]]
    started_at: str
    completed_at: str
    duration_seconds: float
    persisted: bool
    status: str
    error_message: str | None
    per_strategy_equity: dict[str, list[float]] = Field(default_factory=dict)
    """Share of the start capital plus own profit of each strategy, per bar."""
    fill_rules: int = SIMULATION_FILL_RULES
    assumptions: list[str] = Field(default_factory=list)
    """What the numbers take for granted, in words."""

    @property
    def equity_curve_array(self) -> NDArray[np.float64]:
        """Equity curve as NumPy float64 array."""
        return np.array(self.equity_curve, dtype=np.float64)

    @property
    def trade_pnls_array(self) -> NDArray[np.float64]:
        """1-D trade PnL array for MonteCarloSimulator."""
        return np.array([t["pnl"] for t in self.trade_records_list], dtype=np.float64)


# ── Public API ────────────────────────────────────────────────────────────────

__all__: list[str] = [
    "INDICATOR_DISPATCH",
    "INDICATOR_INPUT_COLUMNS",
    "MULTI_OUTPUT_SELECTORS",
    "SIMULATION_FILL_RULES",
    "SIMULATION_TRADE_DTYPE",
    "ExitLimitConfig",
    "ExitStopConfig",
    "IndicatorCondition",
    "IndicatorRef",
    "LimitPriceConfig",
    "OpenPosition",
    "PortfolioSimulator",
    "RankingConfig",
    "SimulationConfig",
    "SimulationResult",
    "StopPriceConfig",
    "compute_stop_price",
    "compute_target_price",
    "to_trade_analysis_input",
    "to_trade_pnls",
    "to_trade_records",
]


# ── Data loading, validation, alignment & indicator precomputation ────────────

_REQUIRED_OHLCV_COLUMNS: frozenset[str] = frozenset({"open", "high", "low", "close", "volume"})
"""The five mandatory OHLCV columns expected in every symbol DataFrame."""

_MEMORY_WARNING_BYTES: int = 2 * 1024 * 1024 * 1024  # 2 GB
"""Log WARNING if estimated DataFrame memory exceeds this threshold (NFR-1 AC-4)."""

_SIMULATION_RUNS_DDL: str = """
CREATE TABLE IF NOT EXISTS simulation_runs (
    run_id TEXT PRIMARY KEY,
    run_label TEXT,
    started_at TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    duration_seconds REAL NOT NULL,
    config_json TEXT NOT NULL,
    symbols_json TEXT NOT NULL,
    bar_size TEXT NOT NULL,
    sec_type TEXT NOT NULL,
    start_date TEXT,
    end_date TEXT,
    initial_capital REAL NOT NULL,
    final_equity REAL NOT NULL,
    num_trades INTEGER NOT NULL,
    metrics_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'completed',
    error_message TEXT
)
"""

_SIMULATION_RUNS_INSERT: str = """
INSERT INTO simulation_runs (
    run_id, run_label, started_at, completed_at, duration_seconds,
    config_json, symbols_json, bar_size, sec_type, start_date, end_date,
    initial_capital, final_equity, num_trades, metrics_json, status, error_message
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


class PortfolioSimulator:
    """Bar-by-bar portfolio simulation engine with cross-symbol ranking.

    Reads OHLCV data from ``ParquetStore``, evaluates config-driven strategies,
    enforces portfolio-level capital constraints, and produces trade-by-trade
    output compatible with downstream analysis tools.

    No imports from ``src/gateway/``, ``src/execution/``, ``src/dashboard/``,
    ``src/notifications/``.
    """

    def __init__(
        self,
        parquet_store: ParquetStore,
        system_config: SystemConfig,
        registry_db_path: Path | None = None,
    ) -> None:
        self._parquet_store = parquet_store
        self._system_config = system_config
        self._registry_db_path = registry_db_path

    # ── Data loading & validation (Req 1.5, 1.6, NFR-5) ──────────────────

    def _load_and_validate_data(
        self,
        symbols: list[str],
        sec_type: str,
        bar_size: str,
        start_date: str | None,
        end_date: str | None,
    ) -> dict[str, pd.DataFrame]:
        """Load OHLCV DataFrames from ``ParquetStore`` and validate each one.

        Returns a ``{symbol: DataFrame}`` dict containing only the symbols
        that passed all validation checks.  Symbols whose Parquet data is
        missing are logged and excluded.

        Raises ``SimulationError`` when *every* requested symbol is excluded.
        """
        loaded: dict[str, pd.DataFrame] = {}

        for symbol in symbols:
            df = self._parquet_store.read(symbol, sec_type, bar_size)
            if df is None:
                logger.warning(
                    "No OHLCV data for %s (%s, %s) — excluding from simulation",
                    symbol,
                    sec_type,
                    bar_size,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            # ── Validate required columns (NFR-5 AC-2) ───────────────
            missing_cols = _REQUIRED_OHLCV_COLUMNS - set(df.columns)
            if missing_cols:
                raise SimulationError(f"Symbol {symbol!r} is missing required OHLCV columns: {sorted(missing_cols)}")

            # ── Validate DatetimeIndex (EC-16, EC-17, EC-18) ──────────
            _validate_datetime_index(df, symbol)

            # ── Validate no zero or negative OHLCV prices (EC-11) ─────
            _validate_positive_prices(df, symbol)

            # ── Extract only OHLCV columns by name (Req 1.6) ─────────
            df = df[list(_REQUIRED_OHLCV_COLUMNS)].copy()

            # ── Apply optional date filtering ─────────────────────────
            if start_date is not None:
                df = df[df.index >= pd.Timestamp(start_date, tz="UTC")]
            if end_date is not None:
                df = df[df.index <= pd.Timestamp(end_date, tz="UTC")]

            if len(df) == 0:
                logger.warning(
                    "Symbol %s has no bars in the requested date range — excluding",
                    symbol,
                    extra={"domain": "[SYSTEM.DATA]"},
                )
                continue

            loaded[symbol] = df

        if not loaded:
            raise SimulationError(
                f"All requested symbols were excluded — no data available for simulation. Symbols attempted: {symbols}"
            )

        # ── Memory budget warning (NFR-1 AC-4) ───────────────────────
        total_bytes = sum(d.memory_usage(deep=True).sum() for d in loaded.values())
        if total_bytes > _MEMORY_WARNING_BYTES:
            logger.warning(
                "Estimated DataFrame memory %.1f MB exceeds 2 GB warning threshold",
                total_bytes / (1024 * 1024),
                extra={"domain": "[SYSTEM.DATA]"},
            )

        return loaded

    # ── DataFrame alignment (Req 1.7) ─────────────────────────────────────

    def _align_dataframes(
        self,
        symbol_data: dict[str, pd.DataFrame],
    ) -> tuple[dict[str, pd.DataFrame], pd.DatetimeIndex]:
        """Align all symbol DataFrames to a common DatetimeIndex.

        The common index is the **union** of all available timestamps.
        Each symbol's DataFrame is reindexed to this union; missing bars
        are forward-filled with the previous bar's close for OHLC columns
        and zero for volume.

        For bars preceding a symbol's first available data point (where no
        prior close exists), OHLCV values remain ``NaN`` so the simulation
        loop can skip that symbol at those bars (Req 1.7).
        """
        # Build the union of all DatetimeIndexes
        all_indices: list[pd.DatetimeIndex] = [df.index for df in symbol_data.values()]
        common_index: pd.DatetimeIndex = all_indices[0]
        for idx in all_indices[1:]:
            common_index = common_index.union(idx)
        common_index = common_index.sort_values()

        aligned: dict[str, pd.DataFrame] = {}
        for symbol, df in symbol_data.items():
            reindexed = df.reindex(common_index)

            # Forward-fill OHLC with previous bar's close
            for col in ("open", "high", "low", "close"):
                reindexed[col] = reindexed["close"].ffill()
                # Re-apply original values where present so originals aren't
                # overwritten by the forward-filled close
                reindexed.loc[df.index, col] = df[col]

            # Fill volume gaps with 0.0
            reindexed["volume"] = reindexed["volume"].fillna(0.0)

            aligned[symbol] = reindexed

        return aligned, common_index

    # ── Indicator dispatch & precomputation (Req 3.1, 3.5, 3.7) ──────────

    def _build_indicator_dispatch(self) -> dict[str, Callable[..., Any]]:
        """Return the static ``INDICATOR_DISPATCH`` dict.

        Exists for testability (can be overridden in subclasses if needed).
        """
        return dict(INDICATOR_DISPATCH)

    def _precompute_indicators(
        self,
        strategies: list[SimulationConfig],
        symbol_data: dict[str, pd.DataFrame],
    ) -> dict[str, dict[str, NDArray[np.float64]]]:
        """Precompute all indicator arrays for every symbol before the loop.

        Returns a nested dict: ``{symbol: {cache_key: array}}``.

        Raw OHLCV arrays are also pre-extracted and stored under keys
        ``"_raw_open"``, ``"_raw_high"``, ``"_raw_low"``, ``"_raw_close"``,
        ``"_raw_volume"`` per the design — used by ``_compute_ranking_score()``
        and ``_compute_position_size()`` to avoid redundant
        ``DataFrameAdapter.extract()`` calls during the simulation loop.
        """
        dispatch = self._build_indicator_dispatch()

        # Collect ALL indicator refs across all strategy sections
        all_refs: list[IndicatorRef] = []
        for strat in strategies:
            all_refs.extend(_collect_indicator_refs(strat))

        indicator_cache: dict[str, dict[str, NDArray[np.float64]]] = {}

        for symbol, df in symbol_data.items():
            cache: dict[str, NDArray[np.float64]] = {}

            # Pre-extract raw OHLCV arrays
            for col in ("open", "high", "low", "close", "volume"):
                cache[f"_raw_{col}"] = DataFrameAdapter.extract(df, col)

            # Compute each unique indicator
            for ref in all_refs:
                cache_key = _build_cache_key(ref)
                if cache_key in cache:
                    continue  # Deduplication

                try:
                    result_array = _compute_indicator_for_symbol(
                        ref,
                        df,
                        cache,
                        dispatch,
                    )
                    cache[cache_key] = result_array
                except Exception:
                    # EC-10: indicator exception → all-NaN, log WARNING
                    logger.warning(
                        "Indicator %s failed for %s — storing NaN array",
                        cache_key,
                        symbol,
                        exc_info=True,
                        extra={"domain": "[SYSTEM.DATA]"},
                    )
                    n_bars = len(df)
                    cache[cache_key] = np.full(n_bars, np.nan, dtype=np.float64)

            indicator_cache[symbol] = cache

        return indicator_cache

    # ── Signal evaluation (Req 3.1, 3.2, 3.6) ────────────────────────────

    def _evaluate_entry_signal(
        self,
        condition: IndicatorCondition,
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
    ) -> bool:
        """Evaluate a single entry/exit condition at bar ``bar_idx``.

        Signal rule semantics (Req 3.2):
        - ``cross_above``:  left[t-1] <= right[t-1] AND left[t] > right[t]
        - ``cross_below``:  left[t-1] >= right[t-1] AND left[t] < right[t]
        - ``threshold_above``: left[t] > right (constant)
        - ``threshold_below``: left[t] < right (constant)

        Returns ``False`` when:
        - Any referenced value is NaN or Inf (Req 3.6)
        - ``bar_idx < 1`` for crossing rules (need prior bar)
        """
        left_key = _build_cache_key(condition.left)
        left_arr = indicator_cache.get(left_key)
        if left_arr is None:
            return False

        rule = condition.rule

        if rule in ("cross_above", "cross_below"):
            return self._evaluate_crossing_rule(condition, left_arr, indicator_cache, bar_idx)

        # threshold rules
        return self._evaluate_threshold_rule(rule, left_arr, bar_idx, condition.right)

    def _evaluate_crossing_rule(
        self,
        condition: IndicatorCondition,
        left_arr: NDArray[np.float64],
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
    ) -> bool:
        """Evaluate cross_above / cross_below at *bar_idx*."""
        if bar_idx < 1:
            return False
        if not isinstance(condition.right, IndicatorRef):
            return False

        right_key = _build_cache_key(condition.right)
        right_arr = indicator_cache.get(right_key)
        if right_arr is None:
            return False

        left_cur = float(left_arr[bar_idx])
        left_prev = float(left_arr[bar_idx - 1])
        right_cur = float(right_arr[bar_idx])
        right_prev = float(right_arr[bar_idx - 1])

        if not (
            np.isfinite(left_cur) and np.isfinite(left_prev) and np.isfinite(right_cur) and np.isfinite(right_prev)
        ):
            return False

        if condition.rule == "cross_above":
            return left_prev <= right_prev and left_cur > right_cur
        return left_prev >= right_prev and left_cur < right_cur

    @staticmethod
    def _evaluate_threshold_rule(
        rule: str,
        left_arr: NDArray[np.float64],
        bar_idx: int,
        right_operand: IndicatorRef | float,
    ) -> bool:
        """Evaluate threshold_above / threshold_below at *bar_idx*."""
        left_val = float(left_arr[bar_idx])
        if not np.isfinite(left_val):
            return False
        right_const = float(right_operand)  # type: ignore[arg-type]
        if rule == "threshold_above":
            return left_val > right_const
        return left_val < right_const

    # ── Ranking score computation (Req 4.1, 4.2, 4.5, 4.6) ──────────────

    def _compute_ranking_score(
        self,
        strategy: SimulationConfig,
        symbol: str,
        indicator_cache: dict[str, dict[str, NDArray[np.float64]]],
        bar_idx: int,
    ) -> float:
        """Compute the ranking score for an entry candidate.

        Uses the scoring function specified in ``strategy.entry_rank``.
        Reads from pre-extracted raw arrays in ``indicator_cache`` to
        keep per-bar cost O(1) for array lookup.

        Returns 0.0 on all edge cases (per ``ranking.py``'s contract, Req 4.6).
        """
        cache = indicator_cache.get(symbol, {})
        close = cache.get("_raw_close")
        if close is None:
            return 0.0
        return _dispatch_ranking_score(strategy.entry_rank, cache, close, bar_idx)

    # ── Position sizing (Req 5.1-5.8) ────────────────────────────────────

    def _compute_position_size(
        self,
        strategy: SimulationConfig,
        symbol: str,
        fill_price: float,
        equity: float,
        indicator_cache: dict[str, dict[str, NDArray[np.float64]]],
        bar_idx: int,
        max_position_pct: float,
        completed_trades: list[dict[str, float]],
    ) -> float:
        """Compute position size at the bar where the entry signal fires.

        Returns 0.0 (skip entry) when the computed size is <= 0, NaN, Inf,
        or when required indicator data (e.g. ATR) is unavailable.
        """
        if fill_price <= 0.0 or equity <= 0.0:
            return 0.0

        max_notional = equity * max_position_pct / 100.0

        if strategy.quantity is None:
            # All-in sizing (Req 5.6)
            qty = max_notional / fill_price
            return _validate_quantity(qty)

        return _dispatch_sizing(
            strategy.quantity,
            strategy.atr_period,
            symbol,
            fill_price,
            equity,
            max_notional,
            indicator_cache,
            bar_idx,
            completed_trades,
        )

    # ── Slippage (Req 9.1, 9.3) ──────────────────────────────────────────

    @staticmethod
    def _apply_slippage(price: float, is_buy: bool, slippage_bps: int) -> float:
        """Apply adverse slippage to a fill price.

        BUY: ``price * (1 + slippage_bps / 10_000)``
        SELL: ``price * (1 - slippage_bps / 10_000)``

        A ``slippage_bps`` of 0 returns the price unchanged (Req 9.3).
        """
        if slippage_bps == 0:
            return price
        adjustment = slippage_bps / 10_000.0
        if is_buy:
            return price * (1.0 + adjustment)
        return price * (1.0 - adjustment)

    # ── Commission (Req 9.2) ─────────────────────────────────────────────

    def _compute_commission(self, quantity: float, price: float, sec_type: str) -> float:
        """Compute commission for a single fill using the config cost model.

        Reads ``self._system_config.backtest.transaction_costs[sec_type]``.
        Falls back to zero if the sec_type has no configured cost model.
        """
        backtest_cfg = getattr(self._system_config, "backtest", None)
        if backtest_cfg is None:
            return 0.0
        costs_dict = getattr(backtest_cfg, "transaction_costs", {})
        sec_key = sec_type.lower()
        # Try exact key first, then common aliases
        tc = costs_dict.get(sec_key) or costs_dict.get(sec_type) or costs_dict.get("equities")
        if tc is None:
            return 0.0

        cost = CommissionRule(tc).commission(to_execution_decimal(quantity), to_execution_decimal(price))
        return float(cost)

    # ── Exit handling (Req 8.1-8.8, 15.3) ────────────────────────────────

    def _evaluate_exit_conditions(
        self,
        position: OpenPosition,
        strategy: SimulationConfig,
        bar_data: dict[str, float],
        indicator_cache: dict[str, NDArray[np.float64]],
        bar_idx: int,
    ) -> tuple[bool, str, float]:
        """Evaluate three exit conditions of an open position on one bar.

        Priority order: a price the open already passed, then ``exit_stop``,
        ``exit_limit`` and ``exit_rule``.

        Returns ``(triggered, exit_type, exit_price)``.  The price of a stop or
        target is the fill price, slippage included.  For ``"rule"`` it is the
        close on which the rule was met: the caller decides when to sell.
        Returns ``(False, "", 0.0)`` when no exit conditions trigger.
        """
        exit_type, price = self._price_exit(position, bar_data)
        if exit_type:
            return (True, exit_type, price)
        if self._exit_rule_met(strategy, indicator_cache, bar_idx):
            return (True, "rule", bar_data["close"])
        return (False, "", 0.0)

    def _price_exit(self, position: OpenPosition, bar_data: dict[str, float]) -> tuple[str, float]:
        """Exit type and fill price of the stop-loss or target on a bar, ``("", 0.0)`` if neither fills.

        The open comes first: a level that the bar opens beyond fills there
        before anything later in the day.  If an entry filled during the bar,
        the open was before it and does not count.

        The stop-loss goes before the target, except on the bar of a triggered
        stop entry under ``bar_direction``.
        """
        fills = self._fill_rule()
        action = "SELL" if position.side == "LONG" else "BUY"
        bar = _day_bar(bar_data)
        at_open = DayBar(bar.day, bar.open, bar.open, bar.open, bar.open)
        levels = [("stop", position.stop_price, fills.stop), ("limit", position.target_price, fills.target)]
        if position.entered == "trigger" and position.same_bar_exit == "bar_direction":
            # The path is open, low, high, close on a rising bar and open, high, low, close on a falling
            # one (mirrored for a short): either way the target can be reached before the stop-loss.
            levels.reverse()
            if not _adverse_after_entry(position, bar):
                levels.pop()
        for seen in (at_open, bar) if position.entered == "open" else (bar,):
            for exit_type, level, fill in levels:
                if level is not None:
                    price = fill(action, to_execution_decimal(level), seen, entered=position.entered)
                    if price is not None:
                        return exit_type, float(price)
        return "", 0.0

    def _exit_rule_met(
        self, strategy: SimulationConfig, indicator_cache: dict[str, NDArray[np.float64]], bar_idx: int
    ) -> bool:
        """Whether all conditions of the exit rule hold on this close."""
        if strategy.exit_rule is None:
            return False
        return all(self._evaluate_entry_signal(cond, indicator_cache, bar_idx) for cond in strategy.exit_rule)

    def _fill_rule(self) -> FillRule:
        return FillRule(self._system_config.backtest.default_slippage_bps)

    # ── Persistence (Req 11.1-11.4) ─────────────────────────────────────

    def _persist_run(self, result: SimulationResult) -> bool:
        """Persist a simulation run to ``simulation_runs`` in ``strategy_registry.sqlite``.

        Returns ``True`` on success, ``False`` if persistence fails (Req 11.4).
        INSERT-only: each run gets a new UUID4 row (Req 11.3).
        """
        if self._registry_db_path is None:
            return False

        db_path = Path(str(self._registry_db_path))
        try:
            conn = sqlite3.connect(str(db_path))
            try:
                conn.execute(_SIMULATION_RUNS_DDL)
                conn.execute(
                    _SIMULATION_RUNS_INSERT,
                    (
                        result.run_id,
                        result.label,
                        result.started_at,
                        result.completed_at,
                        result.duration_seconds,
                        json.dumps([s.model_dump() for s in result.strategies], default=str),
                        json.dumps(result.symbols),
                        result.bar_size,
                        result.sec_type,
                        result.start_date,
                        result.end_date,
                        result.initial_capital,
                        result.final_equity,
                        result.num_trades,
                        json.dumps({**result.metrics, "fill_rules": result.fill_rules}, default=str),
                        result.status,
                        result.error_message,
                    ),
                )
                conn.commit()
            finally:
                conn.close()
        except (sqlite3.Error, OSError):
            logger.warning(
                "Failed to persist simulation run %s to %s",
                result.run_id,
                db_path,
                exc_info=True,
                extra={"domain": "[SYSTEM.DATA]"},
            )
            return False
        return True

    # ── Core simulation loop (Req 1.1-1.8, 6.1-6.7, 14.1-14.4, 15.1-15.4) ─

    def run(  # noqa: PLR0913
        self,
        strategies: list[SimulationConfig] | SimulationConfig,
        symbols: list[str],
        bar_size: str,
        sec_type: str = "STK",
        start_date: str | None = None,
        end_date: str | None = None,
        initial_capital: float = 100_000.0,
        max_positions: int = 20,
        max_positions_per_strategy: int | None = None,
        max_position_pct: float = 100.0,
        label: str | None = None,
    ) -> SimulationResult:
        """Run a complete bar-by-bar portfolio simulation.

        Accepts a single ``SimulationConfig`` or a list for multi-strategy runs.
        All strategies share a common capital pool initialised to *initial_capital*.
        """
        run_id = str(uuid.uuid4())
        started_at = datetime.now(tz=UTC).isoformat()
        import time

        t0 = time.perf_counter()

        # Normalise to list
        strat_list: list[SimulationConfig] = (
            [strategies] if isinstance(strategies, SimulationConfig) else list(strategies)
        )

        try:
            result = self._execute_simulation(
                run_id=run_id,
                label=label,
                strat_list=strat_list,
                symbols=symbols,
                bar_size=bar_size,
                sec_type=sec_type,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                max_positions=max_positions,
                max_positions_per_strategy=max_positions_per_strategy,
                max_position_pct=max_position_pct,
                started_at=started_at,
                t0=t0,
            )
        except SimulationError:
            raise
        except Exception as exc:
            completed_at = datetime.now(tz=UTC).isoformat()
            duration = time.perf_counter() - t0
            return SimulationResult(
                run_id=run_id,
                label=label,
                strategies=strat_list,
                symbols=symbols,
                bar_size=bar_size,
                sec_type=sec_type,
                start_date=start_date,
                end_date=end_date,
                initial_capital=initial_capital,
                final_equity=0.0,
                num_bars=0,
                num_trades=0,
                equity_curve=[],
                metrics={},
                per_strategy_metrics={},
                trade_records_list=[],
                started_at=started_at,
                completed_at=completed_at,
                duration_seconds=duration,
                persisted=False,
                status="error",
                error_message=str(exc),
            )
        return result

    def _execute_simulation(  # noqa: PLR0913
        self,
        *,
        run_id: str,
        label: str | None,
        strat_list: list[SimulationConfig],
        symbols: list[str],
        bar_size: str,
        sec_type: str,
        start_date: str | None,
        end_date: str | None,
        initial_capital: float,
        max_positions: int,
        max_positions_per_strategy: int | None,
        max_position_pct: float,
        started_at: str,
        t0: float,
    ) -> SimulationResult:
        """Inner simulation body extracted from ``run()`` for readability."""
        import time

        # Phase 2: Load and validate data
        symbol_data = self._load_and_validate_data(symbols, sec_type, bar_size, start_date, end_date)
        valid_symbols = list(symbol_data.keys())

        # Phase 3: Align DataFrames
        aligned_data, common_index = self._align_dataframes(symbol_data)
        num_bars = len(common_index)

        # Phase 4: Precompute indicators
        indicator_cache = self._precompute_indicators(strat_list, aligned_data)

        names = [strategy.name for strategy in strat_list]
        if len(set(names)) != len(names):
            raise SimulationError(f"Strategy names must be unique, got {names}")

        # Phase 5: Main bar-by-bar loop
        book = _Book(
            simulator=self,
            strategies=strat_list,
            cache=indicator_cache,
            index=common_index,
            has_bar={symbol: _has_bar(df, common_index) for symbol, df in symbol_data.items()},
            sec_type=sec_type,
            cash=initial_capital,
            max_positions=max_positions,
            max_positions_per_strategy=max_positions_per_strategy,
            max_position_pct=max_position_pct,
        )
        share = initial_capital / len(strat_list)
        equity_curve: list[float] = []
        strategy_curves: dict[str, list[float]] = {name: [] for name in names}
        for bar_idx in range(num_bars):
            book.process_bar(bar_idx)
            equity_curve.append(book.equity(bar_idx))
            for name in names:
                strategy_curves[name].append(share + book.profit(name, bar_idx))
        completed_trades = book.trades

        # Phase 7: Build SIMULATION_TRADE_DTYPE array
        if completed_trades:
            trade_array = np.empty(len(completed_trades), dtype=SIMULATION_TRADE_DTYPE)
            for i, t in enumerate(completed_trades):
                trade_array[i] = tuple(t[f] for f in SIMULATION_TRADE_DTYPE.names)
        else:
            trade_array = np.empty(0, dtype=SIMULATION_TRADE_DTYPE)

        # Phase 8: Per-trade invariant assertions (Req 10.5)
        for i in range(len(trade_array)):
            rec = trade_array[i]
            _assert_trade_invariants(rec, i)

        completed_at = datetime.now(tz=UTC).isoformat()
        duration = time.perf_counter() - t0

        trade_records_list = [
            {name: _numpy_scalar_to_python(trade_array[i][name]) for name in SIMULATION_TRADE_DTYPE.names}
            for i in range(len(trade_array))
        ]

        # Phase 9: Compute metrics via MetricsCalculator
        from src.backtest.metrics import MetricsCalculator
        from src.core.const import BAR_SIZE_MINUTES

        eq_arr = np.array(equity_curve, dtype=np.float64)
        trade_pnl_arr = to_trade_pnls(trade_array) if len(trade_array) > 0 else None
        trade_rec_arr = to_trade_records(trade_array) if len(trade_array) > 0 else None
        bar_dur = BAR_SIZE_MINUTES.get(bar_size, 5.0)
        calculator = MetricsCalculator()
        metrics = calculator.compute_all(
            equity_curve=eq_arr,
            trade_pnls=trade_pnl_arr,
            trade_records=trade_rec_arr,
            bar_duration_minutes=bar_dur,
        )

        # Phase 10: Per-strategy metrics
        per_strategy_metrics: dict[str, dict[str, float]] = {}
        for strat in strat_list:
            strat_trades = [t for t in range(len(trade_array)) if str(trade_array[t]["strategy_name"]) == strat.name]
            if strat_trades:
                strat_pnls = np.array([float(trade_array[t]["pnl"]) for t in strat_trades], dtype=np.float64)
                per_strategy_metrics[strat.name] = calculator.compute_all(
                    equity_curve=np.array(strategy_curves[strat.name], dtype=np.float64),
                    trade_pnls=strat_pnls,
                    bar_duration_minutes=bar_dur,
                )
            else:
                per_strategy_metrics[strat.name] = {}

        result = SimulationResult(
            run_id=run_id,
            label=label,
            strategies=strat_list,
            symbols=valid_symbols,
            bar_size=bar_size,
            sec_type=sec_type,
            start_date=start_date,
            end_date=end_date,
            initial_capital=initial_capital,
            final_equity=equity_curve[-1] if equity_curve else initial_capital,
            num_bars=num_bars,
            num_trades=len(trade_array),
            equity_curve=equity_curve,
            metrics=metrics,
            per_strategy_metrics=per_strategy_metrics,
            trade_records_list=trade_records_list,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=duration,
            persisted=False,
            status="completed",
            error_message=None,
            per_strategy_equity=strategy_curves,
            assumptions=_assumptions(strat_list),
        )

        # Phase 11: Persist to SQLite
        persisted = self._persist_run(result)
        if persisted:
            # Return a copy with persisted=True (frozen model → reconstruct)
            result = result.model_copy(update={"persisted": True})

        return result


# ── Module-level helpers for Layer 6 (simulation loop) ────────────────────────


def _assumptions(strategies: list[SimulationConfig]) -> list[str]:
    """What the numbers of a run take for granted, in words."""
    lines: list[str] = []
    for s in strategies:
        if s.fill_model == "SAME_CLOSE":
            lines.append(f"{s.name}: assumes an order at the close that produced its signal (SAME_CLOSE).")
        if s.fill_model != "STOP":
            continue
        if s.stop_limit_pct is None:
            lines.append(f"{s.name}: stop entries have no price limit, so after a gap they fill at any price.")
        if s.same_bar_exit == "bar_direction":
            lines.append(f"{s.name}: assumes the order of high and low within the entry bar (bar_direction).")
    return lines


@dataclass
class _Book:
    """Cash, positions, waiting orders and closed trades of one run."""

    simulator: PortfolioSimulator
    strategies: list[SimulationConfig]
    cache: dict[str, dict[str, NDArray[np.float64]]]
    index: pd.DatetimeIndex
    has_bar: dict[str, NDArray[np.bool_]]
    sec_type: str
    cash: float
    max_positions: int
    max_positions_per_strategy: int | None
    max_position_pct: float

    def __post_init__(self) -> None:
        backtest = self.simulator._system_config.backtest
        self.slippage_bps: int = backtest.default_slippage_bps
        self.haircut: float = backtest.end_of_data_haircut_pct / 100.0
        self.borrow_rate: float = backtest.short_borrow_pct / 100.0
        self.positions: dict[tuple[str, str, str], OpenPosition] = {}
        self.orders: list[_Order] = []
        self.trades: list[dict[str, Any]] = []
        self.by_name = {strategy.name: strategy for strategy in self.strategies}
        # Results of the closed trades of each strategy, as a running total and one by one for Kelly sizing.
        self.realized = dict.fromkeys(self.by_name, 0.0)
        self.completed: dict[str, list[dict[str, float]]] = {name: [] for name in self.by_name}
        self.last_bar = {symbol: int(np.flatnonzero(has)[-1]) for symbol, has in self.has_bar.items() if has.any()}
        self.marks: dict[str, NDArray[np.float64]] = {
            symbol: pd.Series(np.where(has, self.cache[symbol]["_raw_close"], np.nan)).ffill().to_numpy()
            for symbol, has in self.has_bar.items()
        }

    # ── Order of events on one bar ────────────────────────────────────────

    def process_bar(self, t: int) -> None:
        """Everything that happens on one bar, in the order in which it happens."""
        self._charge_borrow(t)
        orders, self.orders = self.orders, []
        self._exit_at_open(t)

        during_day: list[tuple[_Order, float, EntryMoment]] = []
        for order in orders:
            fill = self._entry_fill(order, t)
            if fill is None:
                continue
            price, moment = fill
            if moment == "open":
                self._fill(order, t, price, moment, slipped=True)
            else:
                during_day.append((order, price, moment))

        for key in list(self.positions):
            self._exit_on_price(key, t)

        for order, price, moment in during_day:
            # A limit entry that the price came back to pays its limit, without slippage.
            if self._fill(order, t, price, moment, slipped=moment == "trigger"):
                self._exit_on_price((order.strategy.name, order.symbol, order.side), t)

        self._read_exit_rules(t)
        self._read_entry_signals(t)
        self._close_where_data_ends(t)

    def _entry_fill(self, order: _Order, t: int) -> tuple[float, EntryMoment] | None:
        """Price and moment at which a waiting order fills on bar *t*, or ``None``: it has expired."""
        if not self.has_bar[order.symbol][t]:
            return None
        bar = self._bar(order.symbol, t)
        action = _entry_action(order.side)
        rule = self.simulator._fill_rule()
        limit = None if order.limit is None else to_execution_decimal(order.limit)
        if order.entry_stop is not None:
            fill = rule.stop_entry(action, to_execution_decimal(order.entry_stop), limit, _day_bar(bar))
            return None if fill is None else (float(fill.price), fill.moment)
        if limit is None:
            return self._slipped(bar["open"], is_buy=order.side == "LONG"), "open"
        price = rule.limit_at_open(action, limit, _day_bar(bar))
        if price is not None:
            return float(price), "open"
        price = rule.limit_after_open(action, limit, _day_bar(bar))
        return None if price is None else (float(price), "return")

    def _charge_borrow(self, t: int) -> None:
        """Borrowing costs of the short positions held since the previous bar."""
        if t == 0:
            return
        days = (self.index[t].date() - self.index[t - 1].date()).days
        for position in self.positions.values():
            if position.side == "SHORT":
                value = position.quantity * float(self.marks[position.symbol][t - 1])
                cost = value * self.borrow_rate * days / 365.0
                position.borrow_cost += cost
                self.cash -= cost

    def _exit_at_open(self, t: int) -> None:
        for key, position in list(self.positions.items()):
            if not self.has_bar[position.symbol][t]:
                continue
            opening = self._bar(position.symbol, t)["open"]
            if position.exit_pending:
                self._close(key, t, self._slipped(opening, is_buy=position.side == "SHORT"), "rule")
            else:
                self._exit_on_price(key, t, {"open": opening, "high": opening, "low": opening, "close": opening})

    def _exit_on_price(self, key: tuple[str, str, str], t: int, bar: dict[str, float] | None = None) -> None:
        """Close a position whose stop-loss or target fills on *bar*, by default the whole bar *t*."""
        position = self.positions[key]
        if not self.has_bar[position.symbol][t]:
            return
        exit_type, price = self.simulator._price_exit(position, bar or self._bar(position.symbol, t))
        if exit_type:
            self._close(key, t, price, exit_type)

    def _read_exit_rules(self, t: int) -> None:
        for key, position in list(self.positions.items()):
            if not self.has_bar[position.symbol][t]:
                continue
            position.entered = "open"
            strategy = self.by_name[position.strategy_name]
            if position.exit_pending or not self.simulator._exit_rule_met(strategy, self.cache[position.symbol], t):
                continue
            if strategy.fill_model == "SAME_CLOSE":
                close = self._bar(position.symbol, t)["close"]
                self._close(key, t, self._slipped(close, is_buy=position.side == "SHORT"), "rule")
            else:
                position.exit_pending = True

    def _read_entry_signals(self, t: int) -> None:
        """Rank the signals of this close and turn them into orders."""
        # A position that is sold at the next open is no longer in the way of a new one.
        held = [p for p in self.positions.values() if not p.exit_pending]
        candidates: list[tuple[float, str, str, SimulationConfig, str]] = []
        for strategy in self.strategies:
            for symbol in sorted(self.cache):
                if not self.has_bar[symbol][t]:
                    continue
                for side in _get_directions(strategy.direction):
                    if any(
                        p.strategy_name == strategy.name
                        and p.symbol == symbol
                        and (p.side == side or strategy.direction == "both")
                        for p in held
                    ):
                        continue
                    if not all(
                        self.simulator._evaluate_entry_signal(cond, self.cache[symbol], t)
                        for cond in strategy.entry_setup
                    ):
                        continue
                    score = self.simulator._compute_ranking_score(strategy, symbol, self.cache, t)
                    candidates.append((score, strategy.name, symbol, strategy, side))

        # Descending score, ties broken by strategy name then symbol
        candidates.sort(key=lambda c: (-c[0], c[1], c[2]))

        for score, name, symbol, strategy, side in candidates:
            if strategy.fill_model == "SAME_CLOSE" and t >= self.last_bar[symbol]:
                continue  # nothing comes after this close
            taken = [p.strategy_name for p in self.positions.values() if not p.exit_pending]
            # An order at the next open is sure to fill, unlike one that waits for a price.
            taken += [o.strategy.name for o in self.orders if o.limit is None and o.entry_stop is None]
            if self._is_full(name, taken):
                continue
            order = self._order(strategy, symbol, side, score, t)
            if order is None:
                continue
            if strategy.fill_model == "SAME_CLOSE":
                price = self._slipped(self._bar(symbol, t)["close"], is_buy=side == "LONG")
                self._fill(order, t, price, "open", slipped=True)
            else:
                self.orders.append(order)

    def _order(self, strategy: SimulationConfig, symbol: str, side: str, score: float, t: int) -> _Order | None:
        """Size, stop-loss and target on the close of bar *t*, or ``None`` if there is no order."""
        close = self._bar(symbol, t)["close"]
        atr = _get_atr_at_bar(self.cache[symbol], strategy.atr_period, t)
        entry_stop: float | None = None
        limit: float | None = None
        if strategy.fill_model == "STOP":
            entry_stop = _resolve_stop_price(strategy, self.cache[symbol], t, side)
            if entry_stop is None:
                return None
            if strategy.stop_limit_pct is not None:
                beyond = strategy.stop_limit_pct / 100.0
                limit = round(entry_stop * (1.0 + beyond if side == "LONG" else 1.0 - beyond), _LEVEL_DECIMALS)
            price = unit_cost = entry_stop if limit is None else limit
            bracket = _stop_entry_bracket(strategy, side, entry_stop, limit, atr)
            if bracket is None:
                return None
            stop_price, target_price = bracket
        else:
            if strategy.fill_model == "LIMIT":
                limit = _resolve_limit_price(strategy, close, side)
            price = close if limit is None else limit
            unit_cost = self._slipped(close, is_buy=side == "LONG") if limit is None else limit
            stop_price = compute_stop_price(side, price, strategy.exit_stop, atr)
            target_price = compute_target_price(side, price, strategy.exit_limit, atr)
        quantity = self.simulator._compute_position_size(
            strategy, symbol, price, self.equity(t), self.cache, t, self.max_position_pct, self.completed[strategy.name]
        )
        # Cash that no waiting order has reserved, with what the sales at the next open will bring.
        available = (
            self.cash
            - sum(order.reserved for order in self.orders)
            + sum(self._value(p, t) for p in self.positions.values() if p.exit_pending)
        )
        if quantity <= 0.0 or quantity * price > available:
            return None

        def cost(shares: float) -> float:
            return shares * unit_cost + self.simulator._compute_commission(shares, unit_cost, self.sec_type)

        # Slippage and commission must be paid too: take fewer shares until they fit.
        while quantity > 0.0 and cost(quantity) > available:
            quantity -= max(1.0, math.ceil((cost(quantity) - available) / unit_cost))
        if quantity <= 0.0:
            return None

        return _Order(
            strategy=strategy,
            symbol=symbol,
            side=side,
            score=score,
            quantity=quantity,
            limit=limit,
            reserved=cost(quantity),
            stop_price=stop_price,
            target_price=target_price,
            entry_stop=entry_stop,
        )

    def _is_full(self, strategy_name: str, taken: list[str]) -> bool:
        """Whether *taken*, one strategy name per position, leaves no room for another one."""
        if len(taken) >= self.max_positions:
            return True
        limit = self.max_positions_per_strategy
        return limit is not None and taken.count(strategy_name) >= limit

    def _fill(self, order: _Order, t: int, price: float, moment: EntryMoment, *, slipped: bool) -> bool:
        """Open the position of an order, unless the positions are full."""
        strategy = order.strategy
        if self._is_full(strategy.name, [p.strategy_name for p in self.positions.values()]):
            return False
        commission = self.simulator._compute_commission(order.quantity, price, self.sec_type)
        self.positions[(strategy.name, order.symbol, order.side)] = OpenPosition(
            strategy_name=strategy.name,
            symbol=order.symbol,
            side=order.side,
            quantity=order.quantity,
            entry_price=price,
            entry_bar=t,
            stop_price=order.stop_price,
            target_price=order.target_price,
            ranking_score=order.score,
            sizing_rule=strategy.quantity.rule_type if strategy.quantity is not None else "all_in",  # type: ignore[union-attr]
            capital_at_entry=self.cash,
            fill_model=strategy.fill_model,
            entry_commission=commission,
            entered=moment,
            entry_slipped=slipped,
            same_bar_exit=strategy.same_bar_exit,
        )
        self.cash -= order.quantity * price + commission
        return True

    def _close_where_data_ends(self, t: int) -> None:
        """Close at the last close what cannot be held any longer."""
        for key, position in list(self.positions.items()):
            if self.last_bar[position.symbol] != t:
                continue
            is_buy = position.side == "SHORT"
            close = self._bar(position.symbol, t)["close"]
            if t == len(self.index) - 1:
                self._close(key, t, self._slipped(close, is_buy=is_buy), "end_of_data")
            else:
                close *= 1.0 + self.haircut if is_buy else 1.0 - self.haircut
                self._close(key, t, self._slipped(close, is_buy=is_buy), "data_ended")

    def _close(self, key: tuple[str, str, str], t: int, price: float, exit_type: str) -> None:
        position = self.positions.pop(key)
        commission = self.simulator._compute_commission(position.quantity, price, self.sec_type)
        gain = (price - position.entry_price) * position.quantity
        if position.side == "SHORT":
            gain = -gain
        # The borrowing costs have left the cash already, the entry commission too.
        self.cash += position.quantity * position.entry_price + gain - commission
        total_commission = position.entry_commission + commission
        pnl = gain - total_commission - position.borrow_cost
        self.realized[position.strategy_name] += pnl
        self.completed[position.strategy_name].append({"pnl": pnl})
        slipped_value = position.entry_price * position.entry_slipped + price * (exit_type != "limit")
        self.trades.append(
            {
                "strategy_name": position.strategy_name,
                "symbol": position.symbol,
                "side": position.side,
                "entry_bar": position.entry_bar,
                "exit_bar": t,
                "entry_price": position.entry_price,
                "exit_price": price,
                "quantity": position.quantity,
                "pnl": pnl,
                "return_pct": pnl / (position.quantity * position.entry_price) * 100.0,
                "duration_bars": t - position.entry_bar,
                "ranking_score": position.ranking_score,
                "sizing_rule": position.sizing_rule,
                "capital_at_entry": position.capital_at_entry,
                "fill_model": position.fill_model,
                "exit_type": exit_type,
                "commission": total_commission,
                "slippage_cost": position.quantity * slipped_value * self.slippage_bps / 10_000.0,
            }
        )

    # ── Values ────────────────────────────────────────────────────────────

    def equity(self, t: int) -> float:
        """All cash, reserved cash included, and the positions at the close of bar *t*."""
        return self.cash + sum(self._value(p, t) for p in self.positions.values())

    def profit(self, strategy_name: str, t: int) -> float:
        """Everything a strategy has gained or lost by the close of bar *t*."""
        return self.realized[strategy_name] + sum(
            self._value(p, t) - p.quantity * p.entry_price - p.entry_commission - p.borrow_cost
            for p in self.positions.values()
            if p.strategy_name == strategy_name
        )

    def _value(self, position: OpenPosition, t: int) -> float:
        mark = float(self.marks[position.symbol][t])
        if position.side == "LONG":
            return position.quantity * mark
        return position.quantity * (2.0 * position.entry_price - mark)

    def _bar(self, symbol: str, t: int) -> dict[str, float]:
        cache = self.cache[symbol]
        return {name: float(cache[f"_raw_{name}"][t]) for name in ("open", "high", "low", "close")}

    def _slipped(self, price: float, *, is_buy: bool) -> float:
        return self.simulator._apply_slippage(price, is_buy, self.slippage_bps)


def _has_bar(df: pd.DataFrame, index: pd.DatetimeIndex) -> NDArray[np.bool_]:
    """On which bars of *index* a symbol has prices of its own."""
    complete = df[["open", "high", "low", "close"]].notna().all(axis=1)
    return np.asarray(complete.reindex(index, fill_value=False), dtype=np.bool_)


def _day_bar(bar: dict[str, float]) -> DayBar:
    """A bar for ``FillRule``, which does not look at the day."""
    return DayBar(date.min, *(to_execution_decimal(bar[name]) for name in ("open", "high", "low", "close")))


def _entry_action(side: str) -> str:
    return "BUY" if side == "LONG" else "SELL"


def _get_atr_at_bar(
    sym_cache: dict[str, NDArray[np.float64]],
    atr_period: int,
    bar_idx: int,
) -> float:
    """Get the ATR value at a specific bar from the indicator cache."""
    atr_key = f"atr_high_low_close_period={atr_period}"
    atr_arr = sym_cache.get(atr_key)
    if atr_arr is None or bar_idx >= len(atr_arr):
        return 0.0
    val = float(atr_arr[bar_idx])
    return val if np.isfinite(val) else 0.0


def _get_directions(direction: str) -> list[str]:
    """Map the direction config to a list of sides to evaluate."""
    if direction == "long":
        return ["LONG"]
    if direction == "short":
        return ["SHORT"]
    return ["LONG", "SHORT"]


def _resolve_limit_price(strategy: SimulationConfig, close: float, side: str) -> float:
    """Compute limit price for a LIMIT fill model entry."""
    if strategy.limit_price is None:
        return close
    if strategy.limit_price.mode == "fixed" and strategy.limit_price.price is not None:
        return strategy.limit_price.price
    if strategy.limit_price.mode == "offset_pct" and strategy.limit_price.offset_pct is not None:
        offset = close * strategy.limit_price.offset_pct / 100.0
        return close - offset if side == "LONG" else close + offset
    return close


def _resolve_stop_price(
    strategy: SimulationConfig, sym_cache: dict[str, NDArray[np.float64]], t: int, side: str
) -> float | None:
    """The level of a stop entry from signal bar *t*, or ``None`` if there is none to be had."""
    config = strategy.stop_price
    if config is None:  # ruled out by the validation of a STOP strategy
        return None
    sign = 1.0 if side == "LONG" else -1.0
    close = float(sym_cache["_raw_close"][t])
    if config.indicator is not None and config.mode == "indicator":
        level = float(sym_cache[_build_cache_key(config.indicator)][t])
    elif config.multiplier is not None and config.mode == "atr":
        atr = _get_atr_at_bar(sym_cache, strategy.atr_period, t)
        level = close + sign * config.multiplier * atr if atr > 0.0 else math.nan
    else:
        level = close + sign * close * (config.offset_pct or 0.0) / 100.0
    return round(level, _LEVEL_DECIMALS) if math.isfinite(level) and level > 0.0 else None


def _stop_entry_bracket(
    strategy: SimulationConfig, side: str, entry_stop: float, limit: float | None, atr: float
) -> tuple[float | None, float | None] | None:
    """Stop-loss and target of a stop entry, or ``None`` if one is missing or on the wrong side.

    Distances are measured from the level. An absolute price stays where it is,
    so that one on the wrong side is noticed. The stop-loss must be beyond the
    level, the target beyond the limit, as for a live order.
    """
    sign = 1.0 if side == "LONG" else -1.0
    stop, target = strategy.exit_stop, strategy.exit_limit
    stop_price = target_price = None
    if stop is not None:
        absolute = stop.price if stop.mode == "absolute" else None
        stop_price = absolute or compute_stop_price(side, entry_stop, stop, atr)
        if stop_price is None or sign * (entry_stop - stop_price) <= 0.0:
            return None
    if target is not None:
        absolute = target.price if target.mode == "absolute" else None
        target_price = absolute or compute_target_price(side, entry_stop, target, atr)
        if target_price is None or sign * (target_price - (entry_stop if limit is None else limit)) <= 0.0:
            return None
    return stop_price, target_price


def _adverse_after_entry(position: OpenPosition, bar: DayBar) -> bool:
    """Whether the price can have reached the stop-loss after a triggered entry, going by the direction of the bar."""
    if position.stop_price is None:
        return False
    stop = to_execution_decimal(position.stop_price)
    if position.side == "LONG":
        return bar.close < bar.open or bar.close <= stop
    return bar.close > bar.open or bar.close >= stop


def _assert_trade_invariants(rec: Any, idx: int) -> None:
    """Assert per-trade invariants (Req 10.5)."""
    entry_bar = int(rec["entry_bar"])
    exit_bar = int(rec["exit_bar"])
    entry_price = float(rec["entry_price"])
    exit_price = float(rec["exit_price"])
    quantity = float(rec["quantity"])
    if entry_bar < 0:
        msg = f"Trade {idx}: entry_bar={entry_bar} < 0"
        raise SimulationError(msg)
    if entry_bar > exit_bar:
        msg = f"Trade {idx}: entry_bar={entry_bar} > exit_bar={exit_bar}"
        raise SimulationError(msg)
    if entry_price <= 0:
        msg = f"Trade {idx}: entry_price={entry_price} <= 0"
        raise SimulationError(msg)
    if exit_price <= 0:
        msg = f"Trade {idx}: exit_price={exit_price} <= 0"
        raise SimulationError(msg)
    if quantity <= 0:
        msg = f"Trade {idx}: quantity={quantity} <= 0"
        raise SimulationError(msg)


def _numpy_scalar_to_python(val: Any) -> object:
    """Convert a numpy scalar to a Python type for JSON serialization."""
    if isinstance(val, np.integer):
        return int(val)
    if isinstance(val, np.floating):
        return float(val)
    if isinstance(val, np.str_):
        return str(val)
    return val


# ── Module-level helpers for Layer 5 (exit handling) ──────────────────────────


def compute_stop_price(
    side: str,
    entry_price: float,
    exit_stop: ExitStopConfig | None,
    atr_value: float,
) -> float | None:
    """Compute the stop-loss price at entry time (Req 8.6).

    For LONG: stop = entry - distance.
    For SHORT: stop = entry + distance.
    Absolute mode takes precedence over ATR-derived values.
    """
    if exit_stop is None:
        return None
    distance = _exit_distance(exit_stop, entry_price, atr_value)
    if distance <= 0.0:
        return None
    if side == "LONG":
        return entry_price - distance
    return entry_price + distance


def compute_target_price(
    side: str,
    entry_price: float,
    exit_limit: ExitLimitConfig | None,
    atr_value: float,
) -> float | None:
    """Compute the profit-target price at entry time (Req 8.6).

    For LONG: target = entry + distance.
    For SHORT: target = entry - distance.
    Absolute mode takes precedence over ATR-derived values.
    """
    if exit_limit is None:
        return None
    distance = _exit_distance(exit_limit, entry_price, atr_value)
    if distance <= 0.0:
        return None
    if side == "LONG":
        return entry_price + distance
    return entry_price - distance


def _exit_distance(
    config: ExitStopConfig | ExitLimitConfig,
    entry_price: float,
    atr_value: float,
) -> float:
    """Compute the raw distance (always positive) for a stop or target config.

    Modes:
    - ``atr``: distance = ATR * multiplier
    - ``pct``: distance = entry_price * pct / 100
    - ``fixed``: distance = offset
    - ``absolute``: distance = abs(entry_price - price)
    """
    if config.mode == "atr":
        mult = config.multiplier if config.multiplier is not None else 2.0
        return atr_value * mult
    if config.mode == "pct":
        pct = config.pct if config.pct is not None else 0.0
        return entry_price * pct / 100.0
    if config.mode == "fixed":
        return config.offset if config.offset is not None else 0.0
    # absolute
    price = config.price if config.price is not None else 0.0
    return abs(entry_price - price)


# ── Module-level helpers for Layer 2 ──────────────────────────────────────────


def _validate_datetime_index(df: pd.DataFrame, symbol: str) -> None:
    """Validate the DatetimeIndex of a loaded DataFrame.

    Checks: monotonically increasing, no duplicates, UTC-aware (EC-16/17/18).
    """
    idx = df.index

    # Must be a DatetimeIndex
    if not isinstance(idx, pd.DatetimeIndex):
        raise SimulationError(f"Symbol {symbol!r} does not have a DatetimeIndex (got {type(idx).__name__})")

    # Must be UTC-aware (EC-18)
    if idx.tz is None:
        raise SimulationError(
            f"Symbol {symbol!r} has a timezone-naive DatetimeIndex. UTC-aware DatetimeIndex required."
        )
    tz_name = str(idx.tz)
    if tz_name != "UTC":
        raise SimulationError(f"Symbol {symbol!r} has non-UTC timezone {tz_name!r}. UTC DatetimeIndex required.")

    # Must be monotonically increasing (EC-16)
    if not idx.is_monotonic_increasing:
        # Find the first out-of-order timestamp for the error message
        diffs = idx[1:] <= idx[:-1]
        first_bad = int(np.argmax(np.asarray(diffs))) + 1
        raise SimulationError(
            f"Symbol {symbol!r} has non-monotonic DatetimeIndex at position "
            f"{first_bad}: {idx[first_bad]} <= {idx[first_bad - 1]}"
        )

    # Must have no duplicates (EC-17)
    if idx.has_duplicates:
        dupes = idx[idx.duplicated(keep="first")]
        raise SimulationError(f"Symbol {symbol!r} has duplicate timestamps. First duplicate: {dupes[0]}")


def _validate_positive_prices(df: pd.DataFrame, symbol: str) -> None:
    """Validate that all OHLCV price columns contain strictly positive values (EC-11).

    Volume is allowed to be zero (synthetic bars have volume=0.0).
    """
    price_cols = ["open", "high", "low", "close"]
    for col in price_cols:
        values = df[col].to_numpy(dtype=np.float64)
        bad_mask = values <= 0.0
        if np.any(bad_mask):
            first_bad_idx = int(np.argmax(bad_mask))
            raise SimulationError(
                f"Symbol {symbol!r} has zero or negative price in column "
                f"{col!r} at position {first_bad_idx}: {values[first_bad_idx]}"
            )


def _collect_indicator_refs(strat: SimulationConfig) -> list[IndicatorRef]:
    """Collect ALL IndicatorRef objects from every section of a strategy config.

    Includes entry_setup, exit_rule, and the ATR indicator implied by
    exit_stop/exit_limit when in ATR mode (Req 3.7).
    """
    refs: list[IndicatorRef] = []

    # entry_setup conditions
    for cond in strat.entry_setup:
        refs.append(cond.left)
        if isinstance(cond.right, IndicatorRef):
            refs.append(cond.right)

    # exit_rule conditions
    if strat.exit_rule is not None:
        for cond in strat.exit_rule:
            refs.append(cond.left)
            if isinstance(cond.right, IndicatorRef):
                refs.append(cond.right)

    # Implicit ATR for stop/target computation (Req 8.6)
    if strat.exit_stop is not None and strat.exit_stop.mode == "atr":
        refs.append(IndicatorRef(indicator="atr", params={"period": strat.atr_period}))
    if strat.exit_limit is not None and strat.exit_limit.mode == "atr":
        refs.append(IndicatorRef(indicator="atr", params={"period": strat.atr_period}))

    # The level of a stop entry
    if strat.stop_price is not None:
        if strat.stop_price.mode == "atr":
            refs.append(IndicatorRef(indicator="atr", params={"period": strat.atr_period}))
        elif strat.stop_price.mode == "indicator" and strat.stop_price.indicator is not None:
            refs.append(strat.stop_price.indicator)

    return refs


def _dispatch_ranking_score(
    rank_config: RankingConfig,
    cache: dict[str, NDArray[np.float64]],
    close: NDArray[np.float64],
    bar_idx: int,
) -> float:
    """Dispatch the ranking score computation to the appropriate function.

    Extracted from ``_compute_ranking_score`` to keep the method body
    within the 6-return PLR0911 budget.
    """
    close_slice = close[: bar_idx + 1]

    if rank_config.score == "momentum":
        return float(momentum_score(close_slice, rank_config.period))

    high = cache.get("_raw_high")
    low = cache.get("_raw_low")
    if high is None or low is None:
        return 0.0
    high_slice = high[: bar_idx + 1]
    low_slice = low[: bar_idx + 1]

    if rank_config.score == "strength":
        return float(strength_score(high_slice, low_slice, close_slice, rank_config.period))

    if rank_config.score == "vol_adj_return":
        return float(vol_adj_return_score(high_slice, low_slice, close_slice, rank_config.period))

    # composite
    return float(
        compute_composite_score(
            close_slice,
            high_slice,
            low_slice,
            rank_config.weights,
            rank_config.lookback_periods,
        )
    )


# ── Module-level helpers for Layer 4 (sizing, commission) ─────────────────────


_MIN_VOL_WINDOW: int = 2
"""Minimum number of bars required to compute log-return volatility."""


def _validate_quantity(qty: float) -> float:
    """Return *qty* in whole shares, rounded down, or 0.0 if that is not at least one (Req 5.4)."""
    if not np.isfinite(qty) or qty < 1.0 - 1e-9:
        return 0.0
    return float(math.floor(qty + 1e-9))


def _dispatch_sizing(  # noqa: PLR0913
    rule: SizingRuleConfig,
    atr_period: int,
    symbol: str,
    fill_price: float,
    equity: float,
    max_notional: float,
    indicator_cache: dict[str, dict[str, NDArray[np.float64]]],
    bar_idx: int,
    completed_trades: list[dict[str, float]],
) -> float:
    """Dispatch to the correct sizing rule and cap at *max_notional*.

    Extracted from ``_compute_position_size`` to stay within PLR0911/PLR0912.
    """
    cache = indicator_cache.get(symbol, {})
    rule_type = rule.rule_type  # type: ignore[union-attr]

    if rule_type in ("fixed_fractional", "atr_scaled"):
        qty = _sizing_atr_based(rule, atr_period, cache, bar_idx, equity)
    elif rule_type == "vol_targeting":
        qty = _sizing_vol_targeting(rule, cache, bar_idx, equity, fill_price)
    elif rule_type == "kelly":
        qty = _sizing_kelly(rule, equity, fill_price, completed_trades)
    else:
        qty = max_notional / fill_price  # fallback: all-in

    # Cap at max_notional (Req 5.3)
    if qty * fill_price > max_notional:
        qty = max_notional / fill_price

    return _validate_quantity(qty)


def _sizing_atr_based(
    rule: SizingRuleConfig,
    atr_period: int,
    cache: dict[str, NDArray[np.float64]],
    bar_idx: int,
    equity: float,
) -> float:
    """Compute position size for fixed_fractional and atr_scaled rules (Req 5.2)."""
    atr_key = f"atr_high_low_close_period={atr_period}"
    atr_arr = cache.get(atr_key)
    if atr_arr is None:
        return 0.0
    atr_val = float(atr_arr[bar_idx])
    if not np.isfinite(atr_val) or atr_val <= 0.0:
        return 0.0

    risk_pct: float = rule.risk_pct  # type: ignore[union-attr]
    atr_mult: float = getattr(rule, "atr_multiplier", 2.0)
    stop_distance = atr_val * atr_mult

    if stop_distance <= 0.0:
        return 0.0

    if rule.rule_type == "fixed_fractional":  # type: ignore[union-attr]
        # qty = (equity * risk_pct) / stop_distance
        return (equity * risk_pct) / stop_distance
    # atr_scaled: qty = (equity * risk_pct) / (ATR * atr_multiplier)
    return (equity * risk_pct) / stop_distance


def _sizing_vol_targeting(
    rule: SizingRuleConfig,
    cache: dict[str, NDArray[np.float64]],
    bar_idx: int,
    equity: float,
    fill_price: float,
) -> float:
    """Compute position size for vol_targeting rule (Req 5.8)."""
    target_vol: float = rule.target_vol  # type: ignore[union-attr]
    lookback: int = rule.lookback_days  # type: ignore[union-attr]

    close_arr = cache.get("_raw_close")
    if close_arr is None or bar_idx < lookback:
        return 0.0

    # Realised vol: annualised std of bar-over-bar log returns
    window = close_arr[bar_idx - lookback : bar_idx + 1]
    if len(window) < _MIN_VOL_WINDOW:
        return 0.0
    log_returns = np.diff(np.log(window))
    if np.any(~np.isfinite(log_returns)):
        return 0.0
    realized_vol = float(np.std(log_returns, ddof=1)) * np.sqrt(252.0)
    if realized_vol <= 0.0:
        return 0.0

    return (equity * target_vol / realized_vol) / fill_price


def _sizing_kelly(
    rule: SizingRuleConfig,
    equity: float,
    fill_price: float,
    completed_trades: list[dict[str, float]],
) -> float:
    """Compute position size for kelly rule (Req 5.7, EC-15)."""
    kelly_fraction: float = rule.kelly_fraction  # type: ignore[union-attr]
    lookback_trades: int = rule.lookback_trades  # type: ignore[union-attr]

    if len(completed_trades) < lookback_trades:
        # Cold-start fallback: 1% of equity (Req 5.7)
        logger.info(
            "Kelly cold-start: %d trades < %d lookback — using 1%% fallback",
            len(completed_trades),
            lookback_trades,
            extra={"domain": "[STRATEGY.EXEC]"},
        )
        return (equity * 0.01) / fill_price

    recent = completed_trades[-lookback_trades:]
    wins = [t["pnl"] for t in recent if t["pnl"] > 0.0]
    losses = [abs(t["pnl"]) for t in recent if t["pnl"] < 0.0]

    win_rate = len(wins) / len(recent) if recent else 0.0
    avg_win = float(np.mean(wins)) if wins else 0.0
    avg_loss = float(np.mean(losses)) if losses else 0.0

    if avg_loss == 0.0 or win_rate == 0.0:
        return (equity * 0.01) / fill_price

    payoff_ratio = avg_win / avg_loss
    full_kelly = win_rate - (1.0 - win_rate) / payoff_ratio
    # Clamp to [0, 1] — negative Kelly means losing strategy
    full_kelly = max(0.0, min(1.0, full_kelly))

    return (equity * full_kelly * kelly_fraction) / fill_price


def _build_cache_key(ref: IndicatorRef) -> str:
    """Build a deterministic cache key for an IndicatorRef.

    Convention: ``"{indicator}_{column}_{param1}={val1}[_{output_selector}]"``
    Parameters are sorted alphabetically by key name.
    """
    # For multi-column indicators, encode all fixed input columns
    input_cols = INDICATOR_INPUT_COLUMNS.get(ref.indicator, [ref.column])
    col_part = ref.column if len(input_cols) == 1 else "_".join(input_cols)

    parts = [ref.indicator, col_part]

    # Sorted params
    if ref.params:
        parts.extend(f"{k}={ref.params[k]}" for k in sorted(ref.params))

    key = "_".join(parts)

    # Append output selector for multi-output indicators
    if ref.output_selector is not None:
        key = f"{key}_{ref.output_selector}"

    return key


def _compute_indicator_for_symbol(
    ref: IndicatorRef,
    df: pd.DataFrame,
    cache: dict[str, NDArray[np.float64]],
    dispatch: dict[str, Callable[..., Any]],
) -> NDArray[np.float64]:
    """Compute a single indicator array for one symbol.

    Uses pre-extracted raw arrays from ``cache`` where available.
    Returns a 1-D float64 array of the same length as ``df``.
    """
    func = dispatch[ref.indicator]
    input_cols = INDICATOR_INPUT_COLUMNS[ref.indicator]

    if len(input_cols) == 1:
        # Single-column indicator: use configurable column
        raw_key = f"_raw_{ref.column}"
        arr = cache[raw_key] if raw_key in cache else DataFrameAdapter.extract(df, ref.column)
        result = func(arr, **ref.params)
    elif ref.indicator in ("atr", "adx"):
        # Fixed multi-column: (high, low, close, period)
        high = cache.get("_raw_high", DataFrameAdapter.extract(df, "high"))
        low = cache.get("_raw_low", DataFrameAdapter.extract(df, "low"))
        close = cache.get("_raw_close", DataFrameAdapter.extract(df, "close"))
        result = func(high, low, close, **ref.params)
    elif ref.indicator == "stochastic":
        # Fixed multi-column: (high, low, close, k_period, d_period)
        high = cache.get("_raw_high", DataFrameAdapter.extract(df, "high"))
        low = cache.get("_raw_low", DataFrameAdapter.extract(df, "low"))
        close = cache.get("_raw_close", DataFrameAdapter.extract(df, "close"))
        result = func(high, low, close, **ref.params)
    elif ref.indicator == "vwap":
        # Fixed multi-column: (price, volume)
        price = cache.get("_raw_close", DataFrameAdapter.extract(df, "close"))
        volume = cache.get("_raw_volume", DataFrameAdapter.extract(df, "volume"))
        result = func(price, volume, **ref.params)
    elif ref.indicator == "obv":
        # Fixed multi-column: (close, volume)
        close = cache.get("_raw_close", DataFrameAdapter.extract(df, "close"))
        volume = cache.get("_raw_volume", DataFrameAdapter.extract(df, "volume"))
        result = func(close, volume, **ref.params)
    else:
        # Fallback for any future indicator
        arr = DataFrameAdapter.extract(df, ref.column)
        result = func(arr, **ref.params)

    # Handle multi-output indicators
    if ref.indicator in _MULTI_OUTPUT_INDICATORS:
        selector_map = MULTI_OUTPUT_SELECTORS[ref.indicator]
        if ref.output_selector is None:
            # Should have been caught by validation, but defensive
            msg = f"Multi-output indicator {ref.indicator!r} missing output_selector"
            raise ValueError(msg)
        idx = selector_map[ref.output_selector]
        return np.asarray(result[idx], dtype=np.float64)

    return np.asarray(result, dtype=np.float64)
