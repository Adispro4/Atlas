"""UniverseBacktestAdapter -- portfolio simulation engine for universe strategies.

Iterates over rebalance dates, calls ``generate_portfolio()``, computes weight
deltas, applies transaction costs and slippage, tracks daily equity and
per-rebalance turnover.  Self-contained NumPy/Pandas engine -- no Zipline dependency.

Requirements traced: Req 4.1-4.11, 5.1-5.5, 10.2-10.5, 12.1-12.4, EC-1-EC-13
"""

from __future__ import annotations

import hashlib
import inspect
import json
import logging
import math
import time
from copy import deepcopy
from pathlib import Path
from typing import TYPE_CHECKING

import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, ValidationError, model_validator

from src.backtest.metrics import MetricsCalculator
from src.strategy.models import PortfolioTarget


if TYPE_CHECKING:
    from datetime import date

    from src.core.config import SystemConfig
    from src.data.historical.parquet_store import ParquetStore
    from src.strategy.base_universe import BaseUniverseStrategy

logger = logging.getLogger(__name__)
_DOMAIN: dict[str, str] = {"domain": "[SYSTEM.DATA]"}

__all__: list[str] = [
    "ANNUALIZATION_FACTORS",
    "UniverseBacktestAdapter",
    "UniverseBacktestResult",
    "apply_slippage",
    "compute_annualized_turnover",
    "compute_split_boundary",
    "compute_turnover",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ANNUALIZATION_FACTORS: dict[str, int] = {"daily": 252, "weekly": 52, "monthly": 12}
"""Annualization multipliers per rebalance frequency."""

_METADATA_SIZE_WARN_BYTES: int = 1_048_576
"""Warn if serialized metadata exceeds 1 MiB."""

_MIN_REBALANCE_DATES: int = 2
"""Minimum executable rebalance dates required."""

_TRADE_DELTA_EPSILON: float = 0.01
"""Minimum dollar delta to trigger a trade (noise filter)."""

_ZERO_SHARE_EPSILON: float = 1e-10
"""Share quantities below this are treated as zero."""


# ---------------------------------------------------------------------------
# Pure helper functions (independently testable)
# ---------------------------------------------------------------------------


def compute_turnover(old_weights: dict[str, float], new_weights: dict[str, float]) -> float:
    """Compute single-rebalance turnover from drifted old weights to new target weights.

    Turnover = sum(abs(new_w - old_w)) / 2 over the union of all symbols.
    """
    all_symbols = set(old_weights) | set(new_weights)
    return sum(abs(new_weights.get(s, 0.0) - old_weights.get(s, 0.0)) for s in all_symbols) / 2.0


def compute_annualized_turnover(mean_turnover: float, frequency: str) -> float:
    """Scale mean per-rebalance turnover to an annualized figure."""
    return mean_turnover * ANNUALIZATION_FACTORS[frequency]


def apply_slippage(open_price: float, slippage_bps: int, is_buy: bool) -> float:
    """Apply adverse slippage to an open price.

    BUY fills at open * (1 + bps/10000), SELL at open * (1 - bps/10000).
    """
    factor = slippage_bps / 10_000
    return open_price * (1.0 + factor) if is_buy else open_price * (1.0 - factor)


def compute_split_boundary(n_rebalance_dates: int, oos_split_ratio: float) -> int:
    """Compute IS/OOS boundary index using floor formula."""
    return int(n_rebalance_dates * (1.0 - oos_split_ratio))


# ---------------------------------------------------------------------------
# Result model
# ---------------------------------------------------------------------------


class UniverseBacktestResult(BaseModel):
    """Structured result from a universe backtest simulation."""

    model_config = {"frozen": True}

    strategy_name: str = Field(pattern=r"^[a-z][a-z0-9_]*$", min_length=1, max_length=64)
    universe_name: str = Field(min_length=1, max_length=64)
    rebalance_frequency: str
    sec_type: str
    bar_size: str
    start_date: str  # ISO 8601
    end_date: str  # ISO 8601
    initial_capital: float = Field(gt=0)
    is_metrics: dict[str, float | None]
    oos_metrics: dict[str, float | None]
    turnover_metrics: dict[str, float]
    equity_curve_is: list[float] = Field(min_length=1)
    equity_curve_oos: list[float] = Field(min_length=1)
    rebalance_dates: list[str]
    per_rebalance_turnover: list[float]
    holdings_per_rebalance: list[int]
    symbols_traded: int = Field(ge=0)
    source_hash: str = Field(min_length=1)
    timeout_exceeded_rebalances: int = Field(ge=0, default=0)

    @model_validator(mode="after")
    def _validate_list_lengths(self) -> UniverseBacktestResult:
        n = len(self.rebalance_dates)
        if len(self.per_rebalance_turnover) != n:
            msg = "per_rebalance_turnover length != rebalance_dates length"
            raise ValueError(msg)
        if len(self.holdings_per_rebalance) != n:
            msg = "holdings_per_rebalance length != rebalance_dates length"
            raise ValueError(msg)
        return self


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _compute_rebalance_dates(
    trading_days: pd.DatetimeIndex,
    frequency: str,
) -> list[pd.Timestamp]:
    """Compute rebalance dates from a trading day index and frequency."""
    if frequency == "daily":
        return list(trading_days)

    if frequency == "weekly":
        seen: set[tuple[int, int]] = set()
        result: list[pd.Timestamp] = []
        for day in trading_days:
            iso = day.isocalendar()
            key = (iso[0], iso[1])
            if key not in seen:
                seen.add(key)
                result.append(day)
        return result

    if frequency == "monthly":
        seen_m: set[tuple[int, int]] = set()
        result_m: list[pd.Timestamp] = []
        for day in trading_days:
            key = (day.year, day.month)
            if key not in seen_m:
                seen_m.add(key)
                result_m.append(day)
        return result_m

    msg = f"Unknown rebalance frequency: {frequency!r}"
    raise ValueError(msg)


def _compute_trading_day_index(
    universe_data: dict[str, pd.DataFrame],
    start_date: date,
    end_date: date,
) -> pd.DatetimeIndex:
    """Compute the intersection of all symbols' trading days within [start, end]."""
    all_indexes = [df.index for df in universe_data.values()]
    common = all_indexes[0]
    for idx in all_indexes[1:]:
        common = common.intersection(idx)

    start_ts = pd.Timestamp(start_date, tz="UTC")
    end_ts = pd.Timestamp(end_date, tz="UTC") + pd.Timedelta(hours=23, minutes=59, seconds=59)
    mask = (common >= start_ts) & (common <= end_ts)
    return common[mask].sort_values()


def _compute_source_hash(strategy: BaseUniverseStrategy) -> str:
    """Compute SHA-256 hash of the strategy's source file."""
    try:
        source_path = inspect.getfile(type(strategy))
        source_bytes = Path(source_path).read_bytes()
        return hashlib.sha256(source_bytes).hexdigest()
    except (TypeError, OSError):
        return hashlib.sha256(type(strategy).__name__.encode()).hexdigest()


def _compute_trade_cost(
    dollar_value: float,
    fill_price: float,
    cost_config: object | None,
) -> float:
    """Compute transaction cost for a single trade using the cost model."""
    if cost_config is None or dollar_value <= 0.0:
        return 0.0

    model = getattr(cost_config, "model", "per_share")
    rate = getattr(cost_config, "rate", 0.0)
    minimum = getattr(cost_config, "minimum", 0.0)
    maximum_pct = getattr(cost_config, "maximum_pct", 100.0)

    if model == "per_share":
        shares = dollar_value / fill_price if fill_price > 0 else 0.0
        raw_cost = shares * rate
        cost = max(raw_cost, minimum)
        max_cost = dollar_value * maximum_pct / 100.0
        return min(cost, max_cost) if max_cost > 0 else cost

    if model == "per_contract":
        return max(rate, minimum)

    if model == "basis_points":
        return dollar_value * rate / 10_000.0

    return 0.0


def _get_price(
    data: dict[str, pd.DataFrame],
    sym: str,
    day: pd.Timestamp,
    col: str,
) -> float:
    """Safely read a price column for a symbol on a given day."""
    df = data.get(sym)
    if df is None or day not in df.index:
        return 0.0
    val = df.loc[day, col]
    if isinstance(val, float) and math.isnan(val):
        if col == "open":
            # EC-9: zero-volume fallback -- use close
            close_val = df.loc[day, "close"]
            logger.warning(
                "[SYSTEM.DATA] Zero-volume on %s for %s -- using close as fill", day.date(), sym, extra=_DOMAIN
            )
            return float(close_val) if not (isinstance(close_val, float) and math.isnan(close_val)) else 0.0
        return 0.0
    return float(val)


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class UniverseBacktestAdapter:
    """Portfolio simulation engine for ``BaseUniverseStrategy`` instances."""

    def __init__(
        self,
        parquet_store: ParquetStore,
        config: SystemConfig,
        metrics_calculator: MetricsCalculator | None = None,
    ) -> None:
        self._store = parquet_store
        self._config = config
        self._metrics = metrics_calculator or MetricsCalculator()

    # ------------------------------------------------------------------ #
    # Public API                                                          #
    # ------------------------------------------------------------------ #

    def run(
        self,
        strategy: BaseUniverseStrategy,
        sec_type: str,
        start_date: date,
        end_date: date,
        initial_capital: float = 100_000.0,
        universe_name: str = "",
        rebalance_fixed_cost_usd: float = 0.0,
    ) -> UniverseBacktestResult:
        """Execute a full universe backtest simulation."""
        universe_data = self._load_universe_data(strategy.universe_symbols, sec_type)
        if not universe_data:
            msg = "All symbols returned no data from ParquetStore -- cannot run simulation"
            raise ValueError(msg)

        trading_days = _compute_trading_day_index(universe_data, start_date, end_date)
        if len(trading_days) < _MIN_REBALANCE_DATES:
            msg = f"Only {len(trading_days)} trading days in range -- need at least {_MIN_REBALANCE_DATES}"
            raise ValueError(msg)

        rebalance_dates = _compute_rebalance_dates(trading_days, strategy.rebalance_frequency)
        rebalance_dates, td_list = self._drop_last_if_no_next(rebalance_dates, trading_days)

        if len(rebalance_dates) < _MIN_REBALANCE_DATES:
            msg = (
                f"Only {len(rebalance_dates)} executable rebalance dates for "
                f"frequency '{strategy.rebalance_frequency}' in [{start_date}, {end_date}] -- need >= 2"
            )
            raise ValueError(msg)

        return self._run_simulation(
            strategy,
            universe_data,
            td_list,
            rebalance_dates,
            sec_type,
            start_date,
            end_date,
            initial_capital,
            universe_name,
            rebalance_fixed_cost_usd,
        )

    # ------------------------------------------------------------------ #
    # Private helpers                                                     #
    # ------------------------------------------------------------------ #

    def _load_universe_data(self, symbols: list[str], sec_type: str) -> dict[str, pd.DataFrame]:
        result: dict[str, pd.DataFrame] = {}
        for sym in symbols:
            df = self._store.read(sym, sec_type, "1 day")
            if df is None:
                logger.warning(
                    "[SYSTEM.DATA] No data for '%s' (sec_type=%s) -- excluding", sym, sec_type, extra=_DOMAIN
                )
                continue
            result[sym] = df
        return result

    def _drop_last_if_no_next(
        self,
        rebalance_dates: list[pd.Timestamp],
        trading_days: pd.DatetimeIndex,
    ) -> tuple[list[pd.Timestamp], list[pd.Timestamp]]:
        td_list = list(trading_days)
        td_set = set(trading_days)
        while rebalance_dates:
            last = rebalance_dates[-1]
            last_idx = td_list.index(last) if last in td_set else -1
            if last_idx < 0 or last_idx + 1 >= len(td_list):
                logger.warning(
                    "[SYSTEM.DATA] Dropped final rebalance %s -- no next-day fill price", last.date(), extra=_DOMAIN
                )
                rebalance_dates = rebalance_dates[:-1]
            else:
                break
        return rebalance_dates, td_list

    def _get_cost_config(self, sec_type: str) -> object | None:
        key_map = {"stk": "equities", "fut": "futures", "opt": "options", "forex": "fx", "cash": "fx"}
        config_key = key_map.get(sec_type.lower(), sec_type.lower())
        return self._config.backtest.transaction_costs.get(config_key)

    def _run_simulation(  # noqa: PLR0913
        self,
        strategy: BaseUniverseStrategy,
        universe_data: dict[str, pd.DataFrame],
        trading_days: list[pd.Timestamp],
        rebalance_dates: list[pd.Timestamp],
        sec_type: str,
        start_date: date,
        end_date: date,
        initial_capital: float,
        universe_name: str,
        rebalance_fixed_cost_usd: float,
    ) -> UniverseBacktestResult:
        slippage_bps = self._config.backtest.default_slippage_bps
        timeout_sec = self._config.backtest.universe_computation_timeout_sec
        cost_config = self._get_cost_config(sec_type)

        shares: dict[str, float] = {}
        cash: float = initial_capital
        equity_curve: list[float] = []
        per_rebalance_turnover: list[float] = []
        holdings_per_rebalance: list[int] = []
        symbols_ever_traded: set[str] = set()
        total_trade_count: int = 0
        total_cost_usd: float = 0.0
        exception_count: int = 0
        timeout_exceeded: int = 0
        executed_count: int = 0

        rebalance_set = set(rebalance_dates)
        td_index = {day: i for i, day in enumerate(trading_days)}
        pending_target: dict[str, float] | None = None
        pending_exec_day: pd.Timestamp | None = None

        for day in trading_days:
            if pending_target is not None and pending_exec_day == day:
                cash, trade_cost, n_trades = self._execute_trades(
                    shares,
                    cash,
                    pending_target,
                    universe_data,
                    day,
                    slippage_bps,
                    cost_config,
                    rebalance_fixed_cost_usd,
                )
                total_cost_usd += trade_cost
                total_trade_count += n_trades
                symbols_ever_traded.update(s for s, w in pending_target.items() if w > 0)
                pending_target = None
                pending_exec_day = None

            if day in rebalance_set:
                result = self._handle_rebalance(
                    strategy,
                    universe_data,
                    shares,
                    cash,
                    day,
                    timeout_sec,
                )
                executed_count += 1
                if result is None:
                    exception_count += 1
                    per_rebalance_turnover.append(0.0)
                    holdings_per_rebalance.append(sum(1 for v in shares.values() if v > 0))
                else:
                    target_weights, turnover_val, timed_out = result
                    if timed_out:
                        timeout_exceeded += 1
                    per_rebalance_turnover.append(turnover_val)
                    holdings_per_rebalance.append(sum(1 for w in target_weights.values() if w > 0))
                    symbols_ever_traded.update(s for s, w in target_weights.items() if w > 0)
                    day_idx = td_index[day]
                    if day_idx + 1 < len(trading_days):
                        pending_target = target_weights
                        pending_exec_day = trading_days[day_idx + 1]

                total_rebalance_count = len(rebalance_dates)
                if executed_count > 0 and exception_count > math.floor(total_rebalance_count * 0.5):
                    logger.error(
                        "[SYSTEM.DATA] Aborting: %d/%d rebalances failed (>50%% of %d planned)",
                        exception_count,
                        executed_count,
                        total_rebalance_count,
                        extra=_DOMAIN,
                    )
                    break

            equity = cash + sum(shares.get(s, 0.0) * _get_price(universe_data, s, day, "close") for s in shares)
            equity_curve.append(equity)

        return self._assemble_result(
            strategy,
            universe_name,
            sec_type,
            start_date,
            end_date,
            initial_capital,
            equity_curve,
            trading_days,
            rebalance_dates,
            per_rebalance_turnover,
            holdings_per_rebalance,
            symbols_ever_traded,
            total_trade_count,
            total_cost_usd,
            timeout_exceeded,
        )

    def _handle_rebalance(
        self,
        strategy: BaseUniverseStrategy,
        universe_data: dict[str, pd.DataFrame],
        shares: dict[str, float],
        cash: float,
        day: pd.Timestamp,
        timeout_sec: int | None,
    ) -> tuple[dict[str, float], float, bool] | None:
        """Generate portfolio and compute turnover. Returns None on failure."""
        truncated = self._build_truncated_data(universe_data, day, strategy.min_warmup_bars)
        if not truncated:
            return None

        t0 = time.perf_counter()
        try:
            raw_result = strategy.generate_portfolio(deepcopy(truncated))
        except Exception:
            logger.exception(
                "[SYSTEM.DATA] generate_portfolio() raised for '%s' at %s", strategy.name, day.date(), extra=_DOMAIN
            )
            return None
        elapsed = time.perf_counter() - t0

        timed_out = False
        if timeout_sec is not None and elapsed > timeout_sec:
            logger.warning(
                "[SYSTEM.DATA] generate_portfolio() took %.2fs (timeout=%ds) for '%s' at %s",
                elapsed,
                timeout_sec,
                strategy.name,
                day.date(),
                extra=_DOMAIN,
            )
            timed_out = True

        try:
            target = (
                raw_result if isinstance(raw_result, PortfolioTarget) else PortfolioTarget.model_validate(raw_result)
            )
        except ValidationError:
            logger.exception(
                "[SYSTEM.DATA] PortfolioTarget validation failed for '%s' at %s",
                strategy.name,
                day.date(),
                extra=_DOMAIN,
            )
            return None

        if target.entry_stop_prices:
            msg = (
                f"Strategy '{strategy.name}' gives entry_stop_prices for {sorted(target.entry_stop_prices)}, and the "
                "universe adapter cannot simulate stop entries. Use 'research.py strategy-backtest' instead."
            )
            raise ValueError(msg)

        valid_symbols = set(strategy.universe_symbols)
        filtered: dict[str, float] = {}
        for sym, weight in target.positions.items():
            if sym not in valid_symbols:
                logger.warning("[SYSTEM.DATA] Symbol '%s' not in universe -- ignoring", sym, extra=_DOMAIN)
                continue
            filtered[sym] = weight

        try:
            meta_size = len(json.dumps(target.metadata, default=str))
            if meta_size > _METADATA_SIZE_WARN_BYTES:
                logger.warning("[SYSTEM.DATA] Metadata size %d bytes exceeds 1 MiB", meta_size, extra=_DOMAIN)
        except (TypeError, ValueError):
            pass

        drifted = self._compute_drifted_weights(shares, cash, universe_data, day)
        return filtered, compute_turnover(drifted, filtered), timed_out

    def _build_truncated_data(
        self,
        universe_data: dict[str, pd.DataFrame],
        day: pd.Timestamp,
        min_warmup_bars: int,
    ) -> dict[str, pd.DataFrame]:
        truncated: dict[str, pd.DataFrame] = {}
        for sym, df in universe_data.items():
            sub = df.loc[df.index <= day]
            if len(sub) >= min_warmup_bars:
                truncated[sym] = sub
        return truncated

    def _compute_drifted_weights(
        self,
        shares: dict[str, float],
        cash: float,
        universe_data: dict[str, pd.DataFrame],
        day: pd.Timestamp,
    ) -> dict[str, float]:
        total = cash + sum(shares.get(s, 0.0) * _get_price(universe_data, s, day, "close") for s in shares)
        if total <= 0:
            return {}
        return {s: (qty * _get_price(universe_data, s, day, "close")) / total for s, qty in shares.items() if qty > 0}

    def _execute_trades(
        self,
        shares: dict[str, float],
        cash: float,
        target_weights: dict[str, float],
        universe_data: dict[str, pd.DataFrame],
        exec_day: pd.Timestamp,
        slippage_bps: int,
        cost_config: object | None,
        fixed_cost: float,
    ) -> tuple[float, float, int]:
        """Execute trades, return (new_cash, total_cost, trade_count). Mutates shares."""
        total_equity = cash + sum(shares.get(s, 0.0) * _get_price(universe_data, s, exec_day, "open") for s in shares)
        if total_equity <= 0:
            return cash, 0.0, 0

        new_cash = cash
        total_cost = 0.0
        trade_count = 0
        all_symbols = set(target_weights) | set(shares)

        for sym in all_symbols:
            target_w = target_weights.get(sym, 0.0)
            open_price = _get_price(universe_data, sym, exec_day, "open")
            if open_price <= 0:
                continue

            target_value = target_w * total_equity
            current_value = shares.get(sym, 0.0) * open_price
            delta_value = target_value - current_value

            if abs(delta_value) < _TRADE_DELTA_EPSILON:
                continue

            is_buy = delta_value > 0
            fill_price = apply_slippage(open_price, slippage_bps, is_buy)
            if fill_price <= 0:
                continue

            delta_shares = abs(delta_value) / fill_price
            trade_cost = _compute_trade_cost(abs(delta_value), fill_price, cost_config)
            total_cost += trade_cost
            trade_count += 1

            if is_buy:
                shares[sym] = shares.get(sym, 0.0) + delta_shares
                new_cash -= delta_shares * fill_price + trade_cost
            else:
                shares[sym] = shares.get(sym, 0.0) - delta_shares
                new_cash += delta_shares * fill_price - trade_cost
                if shares[sym] < _ZERO_SHARE_EPSILON:
                    shares[sym] = 0.0

        new_cash -= fixed_cost
        total_cost += fixed_cost
        return new_cash, total_cost, trade_count

    def _assemble_result(  # noqa: PLR0913
        self,
        strategy: BaseUniverseStrategy,
        universe_name: str,
        sec_type: str,
        start_date: date,
        end_date: date,
        initial_capital: float,
        equity_curve: list[float],
        trading_days: list[pd.Timestamp],
        rebalance_dates: list[pd.Timestamp],
        per_rebalance_turnover: list[float],
        holdings_per_rebalance: list[int],
        symbols_ever_traded: set[str],
        total_trade_count: int,
        total_cost_usd: float,
        timeout_exceeded: int,
    ) -> UniverseBacktestResult:
        oos_ratio = self._config.backtest.oos_split_ratio
        boundary = compute_split_boundary(len(rebalance_dates), oos_ratio)
        boundary = max(boundary, 1)
        boundary = min(boundary, len(rebalance_dates) - 1)

        # Date-aligned equity curve split: map the boundary rebalance date
        # to its position in the trading-day index so the IS/OOS cut falls
        # on the actual date rather than a proportional index estimate.
        n_eq = len(equity_curve)
        if rebalance_dates and trading_days:
            boundary_date = rebalance_dates[boundary]
            td_lookup = {day: i for i, day in enumerate(trading_days)}
            is_end_idx = td_lookup.get(boundary_date, int(n_eq * (boundary / len(rebalance_dates))))
            is_end_idx = max(1, min(is_end_idx, n_eq - 1))
        else:
            is_end_idx = max(1, n_eq // 2)

        eq_is = equity_curve[:is_end_idx] or [initial_capital]
        eq_oos = equity_curve[is_end_idx:] or [equity_curve[-1] if equity_curve else initial_capital]

        _warn_short_period("IS", len(eq_is))
        _warn_short_period("OOS", len(eq_oos))

        is_metrics = self._metrics.compute_all(
            equity_curve=np.array(eq_is, dtype=np.float64),
            bar_duration_minutes=390.0,
        )
        oos_metrics = self._metrics.compute_all(
            equity_curve=np.array(eq_oos, dtype=np.float64),
            bar_duration_minutes=390.0,
        )

        turnovers = per_rebalance_turnover
        mean_to = float(np.mean(turnovers)) if turnovers else 0.0
        annual_to = compute_annualized_turnover(mean_to, strategy.rebalance_frequency)

        return UniverseBacktestResult(
            strategy_name=strategy.name,
            universe_name=universe_name or "unnamed",
            rebalance_frequency=strategy.rebalance_frequency,
            sec_type=sec_type,
            bar_size="1 day",
            start_date=start_date.isoformat(),
            end_date=end_date.isoformat(),
            initial_capital=initial_capital,
            is_metrics=is_metrics,
            oos_metrics=oos_metrics,
            turnover_metrics={
                "mean_turnover": mean_to,
                "annualized_turnover": annual_to,
                "total_trades": float(total_trade_count),
                "total_cost_usd": total_cost_usd,
            },
            equity_curve_is=eq_is,
            equity_curve_oos=eq_oos,
            rebalance_dates=[d.date().isoformat() for d in rebalance_dates],
            per_rebalance_turnover=per_rebalance_turnover,
            holdings_per_rebalance=holdings_per_rebalance,
            symbols_traded=len(symbols_ever_traded),
            source_hash=_compute_source_hash(strategy),
            timeout_exceeded_rebalances=timeout_exceeded,
        )


def _warn_short_period(label: str, n_days: int) -> None:
    _min_reliable = 3
    if n_days < _min_reliable:
        logger.warning(
            "[SYSTEM.DATA] %s period has only %d days -- metrics may be unreliable", label, n_days, extra=_DOMAIN
        )
