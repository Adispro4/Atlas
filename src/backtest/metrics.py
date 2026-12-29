"""Performance metric computation for the parameter sweep engine.

Provides institutional-grade metric functions, a named registry mapping,
default polarity configuration, and a MetricsCalculator class for batch
computation. All functions operate on numpy float64 arrays exclusively.

No imports from src/live/, src/dashboard/, or src/notifications/.

Requirement Trace: Req 5.1 to 5.11
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Mapping

    from numpy.typing import NDArray

    from src.backtest._types import MetricFn

__all__: list[str] = [
    "METRIC_POLARITY",
    "METRIC_REGISTRY",
    "TRADING_DAYS_PER_YEAR",
    "MetricsCalculator",
    "avg_drawdown",
    "avg_loser_duration",
    "avg_loss_dollars",
    "avg_loss_pct",
    "avg_return_per_trade",
    "avg_win_dollars",
    "avg_win_pct",
    "avg_winner_duration",
    "cagr",
    "calmar_ratio",
    "format_stats",
    "max_drawdown",
    "max_drawdown_duration",
    "num_trades",
    "profit_factor",
    "return_mean",
    "return_volatility",
    "sharpe_ratio",
    "sortino_ratio",
    "time_in_market_pct",
    "total_return",
    "win_rate",
]

logger = logging.getLogger(__name__)

TRADING_DAYS_PER_YEAR: int = 252
"""Annualization factor for daily return-based metrics."""

_MIN_SAMPLE_STD_OBSERVATIONS: int = 2
"""Minimum observations required for a sample standard deviation (ddof=1)."""


# ── Internal Helpers ──────────────────────────────────────────────────────────


def _sample_std(values: NDArray[np.float64]) -> float:
    """Sample standard deviation (``ddof=1``), returning NaN when undefined.

    ``np.std(values, ddof=1)`` needs at least two observations: with a single
    value the divisor ``N - ddof`` is zero, so numpy emits
    ``RuntimeWarning: Degrees of freedom <= 0 for slice`` and returns NaN.
    ``np.errstate`` does not suppress that — it is a Python warning, not a
    floating-point error state.

    Every caller in this module already treats NaN as "not computable", so
    short-circuiting to NaN below the minimum sample size is behaviour-
    preserving while removing the spurious warning at its source. A
    two-point equity curve yields exactly one return, which is precisely the
    case that triggered it.

    Parameters
    ----------
    values : NDArray[np.float64]
        1-D float64 array of observations.

    Returns
    -------
    float
        Sample standard deviation, or NaN when fewer than two observations.
    """
    if len(values) < _MIN_SAMPLE_STD_OBSERVATIONS:
        return float("nan")
    # errstate retained for genuine fp-invalid cases (NaN/inf inside values).
    with np.errstate(invalid="ignore", divide="ignore"):
        return float(np.std(values, ddof=1))


def _equity_returns(equity_curve: NDArray[np.float64]) -> NDArray[np.float64]:
    """Compute per-bar percentage returns from an equity curve.

    Guards against zero values in the denominator (``equity_curve[:-1]``)
    by producing ``0.0`` for any bar where the prior equity was zero.
    This avoids ``RuntimeWarning: divide by zero encountered in divide``
    while keeping results mathematically correct for valid inputs.

    Parameters
    ----------
    equity_curve : NDArray[np.float64]
        1-D float64 equity curve with at least 2 values.

    Returns
    -------
    NDArray[np.float64]
        Per-bar returns of length ``len(equity_curve) - 1``.
    """
    diffs = np.diff(equity_curve)
    denominators = equity_curve[:-1]
    out = np.zeros_like(diffs)
    mask = denominators != 0.0
    with np.errstate(invalid="ignore"):
        np.divide(diffs, denominators, out=out, where=mask)
    return out


# ── Metric Functions ──────────────────────────────────────────────────────────


def sharpe_ratio(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Annualized Sharpe ratio from an equity curve.

    Computes daily returns from the equity curve, then:
        sharpe = mean(returns) / std(returns) * sqrt(252)

    Returns NaN if the equity curve has fewer than 2 points or
    if the standard deviation of returns is zero.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")

    returns = _equity_returns(equity_curve)

    std = _sample_std(returns)
    if std == 0.0 or np.isnan(std):
        return float("nan")

    mean_return = np.mean(returns)
    return float(mean_return / std * np.sqrt(TRADING_DAYS_PER_YEAR))


def sortino_ratio(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Annualized Sortino ratio from an equity curve.

    Uses downside deviation (std of negative returns only) as the
    denominator instead of total standard deviation.

    Returns NaN if the equity curve has fewer than 2 points or
    if the downside deviation is zero.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")

    returns = _equity_returns(equity_curve)

    downside_returns = returns[returns < 0]
    if len(downside_returns) == 0:
        return float("nan")

    downside_std = _sample_std(downside_returns)
    if downside_std == 0.0 or np.isnan(downside_std):
        return float("nan")

    mean_return = np.mean(returns)
    return float(mean_return / downside_std * np.sqrt(TRADING_DAYS_PER_YEAR))


def max_drawdown(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Maximum peak-to-trough percentage decline.

    Returns a non-positive value (0.0 for a monotonically increasing curve).
    Returns NaN if the equity curve is empty.
    """
    if len(equity_curve) == 0:
        return float("nan")

    cumulative_max = np.maximum.accumulate(equity_curve)

    # Avoid division by zero where cumulative_max is 0
    with np.errstate(divide="ignore", invalid="ignore"):
        drawdowns = (equity_curve - cumulative_max) / cumulative_max

    # Replace any NaN/inf from division by zero with 0
    drawdowns = np.where(np.isfinite(drawdowns), drawdowns, 0.0)

    return float(np.min(drawdowns))


def calmar_ratio(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:
    """Calmar ratio: annualized return / abs(max drawdown).

    Returns NaN if max drawdown is zero (no decline occurred) or
    if the equity curve has fewer than 2 points.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")

    dd = max_drawdown(equity_curve, trade_pnls)
    if dd == 0.0:
        return float("nan")

    # Annualized return: total return scaled to one year
    total_return = (equity_curve[-1] - equity_curve[0]) / equity_curve[0]
    n_periods = len(equity_curve) - 1
    annualized_return = total_return * (TRADING_DAYS_PER_YEAR / n_periods)

    return float(annualized_return / abs(dd))


def win_rate(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Fraction of profitable trades.

    Returns NaN if trade_pnls is None or has zero length.
    """
    if trade_pnls is None or len(trade_pnls) == 0:
        return float("nan")

    n_winners = np.sum(trade_pnls > 0)
    return float(n_winners / len(trade_pnls))


def profit_factor(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Gross profits divided by absolute value of gross losses.

    Returns NaN if trade_pnls is None, has zero length, or
    if there are no losing trades (denominator would be zero).
    """
    if trade_pnls is None or len(trade_pnls) == 0:
        return float("nan")

    gross_profits = np.sum(trade_pnls[trade_pnls > 0])
    gross_losses = np.sum(trade_pnls[trade_pnls < 0])

    if gross_losses == 0.0:
        return float("nan")

    return float(gross_profits / abs(gross_losses))


# ── Extended Metric Functions (Task 13.5) ─────────────────────────────────────


def total_return(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Total return as a fraction: (final - initial) / initial.

    Returns NaN if the equity curve has fewer than 2 points or
    initial equity is zero.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")
    if equity_curve[0] == 0.0:
        return float("nan")
    return float((equity_curve[-1] - equity_curve[0]) / equity_curve[0])


def cagr(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Compound annual growth rate assuming 252 bars/year.

    CAGR = (final/initial)^(252/n_bars) - 1

    Returns NaN if fewer than 2 points or initial equity is zero/negative.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")
    if equity_curve[0] <= 0.0:
        return float("nan")

    n_periods = len(equity_curve) - 1
    total = equity_curve[-1] / equity_curve[0]
    if total <= 0.0:
        return float("nan")

    annualization_power = TRADING_DAYS_PER_YEAR / n_periods
    return float(total**annualization_power - 1.0)


def num_trades(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Number of completed round-trip trades.

    Returns 0.0 if trade_pnls is None or empty.
    """
    if trade_pnls is None:
        return 0.0
    return float(len(trade_pnls))


def avg_win_pct(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean return percentage of winning trades.

    Uses trade_records if available (stored on the MetricsCalculator context),
    otherwise returns NaN. Computed from the return_pct field of trade records.
    """
    # This function uses trade_records passed via the extended signature
    # The MetricsCalculator handles routing — see compute_all()
    return float("nan")


def avg_loss_pct(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean return percentage of losing trades (negative value).

    Returns NaN if no losing trades or no trade records.
    """
    return float("nan")


def avg_win_dollars(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean dollar PnL of winning trades.

    Returns NaN if trade_pnls is None or has no winners.
    """
    if trade_pnls is None or len(trade_pnls) == 0:
        return float("nan")
    winners = trade_pnls[trade_pnls > 0]
    if len(winners) == 0:
        return float("nan")
    return float(np.mean(winners))


def avg_loss_dollars(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean dollar PnL of losing trades (negative value).

    Returns NaN if trade_pnls is None or has no losers.
    """
    if trade_pnls is None or len(trade_pnls) == 0:
        return float("nan")
    losers = trade_pnls[trade_pnls < 0]
    if len(losers) == 0:
        return float("nan")
    return float(np.mean(losers))


def avg_return_per_trade(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean dollar PnL across all trades.

    Returns NaN if trade_pnls is None or empty.
    """
    if trade_pnls is None or len(trade_pnls) == 0:
        return float("nan")
    return float(np.mean(trade_pnls))


def avg_winner_duration(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean duration (bars) of winning trades.

    Returns NaN unconditionally. This is a registry stub — actual computation
    is performed by MetricsCalculator._compute_record_metrics() which overrides
    this value when structured trade_records are available. The stub exists to
    maintain a complete METRIC_REGISTRY mapping for polarity/weight lookups.
    """
    return float("nan")


def avg_loser_duration(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean duration (bars) of losing trades.

    Returns NaN unconditionally. This is a registry stub — actual computation
    is performed by MetricsCalculator._compute_record_metrics() which overrides
    this value when structured trade_records are available. The stub exists to
    maintain a complete METRIC_REGISTRY mapping for polarity/weight lookups.
    """
    return float("nan")


def avg_drawdown(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Mean of all drawdown troughs (average underwater depth).

    Returns NaN if the equity curve is empty or has no drawdown.
    """
    if len(equity_curve) == 0:
        return float("nan")

    cumulative_max = np.maximum.accumulate(equity_curve)
    with np.errstate(divide="ignore", invalid="ignore"):
        drawdowns = (equity_curve - cumulative_max) / cumulative_max
    drawdowns = np.where(np.isfinite(drawdowns), drawdowns, 0.0)

    # Only consider bars in drawdown (< 0)
    underwater = drawdowns[drawdowns < 0]
    if len(underwater) == 0:
        return 0.0
    return float(np.mean(underwater))


def max_drawdown_duration(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Longest drawdown period in bars (peak-to-recovery or peak-to-end).

    Note: This returns raw bar count. The MetricsCalculator converts to hours
    using bar_duration_minutes when composing the final output.

    Returns 0.0 if no drawdown exists. Returns NaN if equity curve is empty.
    """
    if len(equity_curve) == 0:
        return float("nan")

    cumulative_max = np.maximum.accumulate(equity_curve)
    in_drawdown = equity_curve < cumulative_max

    max_duration = 0
    current_duration = 0
    for underwater in in_drawdown:
        if underwater:
            current_duration += 1
            max_duration = max(max_duration, current_duration)
        else:
            current_duration = 0

    return float(max_duration)


def return_mean(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Arithmetic mean of per-bar returns.

    Returns NaN if fewer than 2 equity points.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")
    returns = _equity_returns(equity_curve)
    return float(np.mean(returns))


def return_volatility(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Standard deviation of per-bar returns.

    Returns NaN if fewer than 2 equity points or zero variance.
    """
    if len(equity_curve) < 2:  # noqa: PLR2004
        return float("nan")
    returns = _equity_returns(equity_curve)
    vol = _sample_std(returns)
    if np.isnan(vol):
        return float("nan")
    return float(vol)


def time_in_market_pct(equity_curve: NDArray[np.float64], trade_pnls: NDArray[np.float64] | None) -> float:  # noqa: ARG001
    """Total bars in position / total bars * 100.

    Returns NaN unconditionally. This is a registry stub — actual computation
    is performed by MetricsCalculator._compute_record_metrics() which overrides
    this value when structured trade_records are available. The stub exists to
    maintain a complete METRIC_REGISTRY mapping for polarity/weight lookups.
    """
    return float("nan")


# ── Registry ──────────────────────────────────────────────────────────────────

# Two-Layer Metric Architecture:
#
# Layer 1 (METRIC_REGISTRY): Pure functions with the MetricFn signature
#   (equity_curve, trade_pnls) -> float. These handle equity-curve-only
#   and trade-pnl-only metrics. Functions that require structured trade
#   records (durations, return percentages, time-in-market) return NaN
#   here as stubs — they exist so METRIC_POLARITY and MetricWeights can
#   reference them by name for ranking/normalization.
#
# Layer 2 (MetricsCalculator): Wraps the registry calls and then overrides
#   stub values using _compute_record_metrics() and _compute_annualized_metrics()
#   when richer inputs (trade_records structured array, bar_duration_minutes)
#   are available. MetricsCalculator is the canonical public interface — direct
#   registry function calls are only useful for simple equity-curve metrics.


METRIC_REGISTRY: dict[str, MetricFn] = {
    "sharpe": sharpe_ratio,
    "sortino": sortino_ratio,
    "max_drawdown": max_drawdown,
    "calmar": calmar_ratio,
    "win_rate": win_rate,
    "profit_factor": profit_factor,
    "total_return": total_return,
    "cagr": cagr,
    "num_trades": num_trades,
    "avg_win_pct": avg_win_pct,
    "avg_loss_pct": avg_loss_pct,
    "avg_win_dollars": avg_win_dollars,
    "avg_loss_dollars": avg_loss_dollars,
    "avg_winner_duration": avg_winner_duration,
    "avg_loser_duration": avg_loser_duration,
    "avg_drawdown": avg_drawdown,
    "max_drawdown_duration": max_drawdown_duration,
    "return_mean": return_mean,
    "return_volatility": return_volatility,
    "time_in_market_pct": time_in_market_pct,
}
"""Maps metric names to their computation functions."""

METRIC_POLARITY: dict[str, str] = {
    "sharpe": "positive",
    "sortino": "positive",
    "max_drawdown": "positive",  # negative values; less-negative = better = higher
    "calmar": "positive",
    "win_rate": "positive",
    "profit_factor": "positive",
    "total_return": "positive",
    "cagr": "positive",
    "num_trades": "positive",
    "avg_win_pct": "positive",
    "avg_loss_pct": "positive",  # negative values; less-negative = better = higher
    "avg_win_dollars": "positive",
    "avg_loss_dollars": "positive",  # negative values; less-negative = better = higher
    "avg_winner_duration": "negative",  # positive values; lower duration = better
    "avg_loser_duration": "negative",  # positive values; lower duration = better
    "avg_drawdown": "positive",  # negative values; less-negative = better = higher
    "max_drawdown_duration": "negative",  # positive values; lower duration = better
    "return_mean": "positive",
    "return_volatility": "negative",  # positive values; lower volatility = better
    "time_in_market_pct": "positive",
}
"""Default polarity per metric: 'positive' = higher raw value is better.

For metrics returning negative values (max_drawdown, avg_drawdown, avg_loss_pct,
avg_loss_dollars), polarity is 'positive' because less-negative = numerically
higher = better. The 'negative' polarity is for positive-valued metrics where
lower is better (durations, volatility).
"""


# ── MetricsCalculator ─────────────────────────────────────────────────────────


class MetricsCalculator:
    """Computes all registered metrics for an equity curve and trade PnLs.

    Delegates to METRIC_REGISTRY functions for standard metrics. For metrics
    that require per-trade structured records (durations, return percentages,
    time in market), computes them directly from the trade_records array.

    Duration metrics are output in hours. The caller provides bar_duration_minutes
    to convert bar counts to real time (e.g., 5-min bars → 5 minutes per bar).
    """

    def compute_all(
        self,
        equity_curve: NDArray[np.float64],
        trade_pnls: NDArray[np.float64] | None = None,
        trade_records: NDArray[Any] | None = None,
        bar_duration_minutes: float = 5.0,
        close: NDArray[np.float64] | None = None,
    ) -> dict[str, float]:
        """Compute all registered metrics.

        Parameters
        ----------
        equity_curve:
            1-D float64 array of cumulative portfolio equity values.
        trade_pnls:
            1-D float64 array of individual trade PnL values, or None.
        trade_records:
            Structured array with TRADE_RECORD_DTYPE fields, or None.
        bar_duration_minutes:
            Duration of one bar in minutes. Used to convert bar-count durations
            to hours for human-readable output. Default: 5.0 (5-min bars).
        close:
            1-D float64 array of underlying close prices (same length as equity_curve).
            Used to compute benchmark_return (buy-and-hold). None if unavailable.

        Returns
        -------
        dict[str, float]
            Mapping of metric name to computed value (may include NaN).
        """
        results: dict[str, float] = {}
        for name, func in METRIC_REGISTRY.items():
            results[name] = func(equity_curve, trade_pnls)

        # Override annualized metrics with correct bar-size-aware scaling.
        # Registry functions assume 252 bars/year (daily). For intraday bars,
        # bars_per_year = (trading_minutes_per_day / bar_duration_minutes) * 252.
        trading_minutes_per_day = 390.0  # 6.5 hours RTH
        bars_per_year = (trading_minutes_per_day / bar_duration_minutes) * TRADING_DAYS_PER_YEAR
        results.update(self._compute_annualized_metrics(equity_curve, trade_pnls, bars_per_year))

        # Add equity start/end
        if len(equity_curve) > 0:
            results["start_equity"] = float(equity_curve[0])
            results["end_equity"] = float(equity_curve[-1])
        else:
            results["start_equity"] = float("nan")
            results["end_equity"] = float("nan")

        # Add winner/loser counts
        if trade_pnls is not None and len(trade_pnls) > 0:
            results["num_winners"] = float(np.sum(trade_pnls > 0))
            results["num_losers"] = float(np.sum(trade_pnls < 0))
        else:
            results["num_winners"] = 0.0
            results["num_losers"] = 0.0

        # Override record-dependent metrics with actual values from trade_records
        if trade_records is not None and len(trade_records) > 0:
            results.update(self._compute_record_metrics(equity_curve, trade_records, bar_duration_minutes))

        # Compute avg_drawdown_duration and total_time_in_drawdown in hours
        avg_dd_dur, total_dd_time = self._compute_avg_drawdown_duration(equity_curve, bar_duration_minutes)
        results["avg_drawdown_duration"] = avg_dd_dur
        results["total_time_in_drawdown_hours"] = total_dd_time

        # Convert max_drawdown_duration from bars to hours
        hours_per_bar = bar_duration_minutes / 60.0
        raw_max_dd_dur = results.get("max_drawdown_duration", 0.0)
        if not np.isnan(raw_max_dd_dur):
            results["max_drawdown_duration"] = raw_max_dd_dur * hours_per_bar

        # ── Vectorbt-style additional metrics ──
        results.update(self._compute_additional_metrics(equity_curve, trade_pnls, trade_records, close))

        return results

    def _compute_additional_metrics(
        self,
        equity_curve: NDArray[np.float64],
        trade_pnls: NDArray[np.float64] | None,
        trade_records: NDArray[Any] | None,
        close: NDArray[np.float64] | None = None,
    ) -> dict[str, float]:
        """Compute vectorbt-style metrics not in the base registry.

        Adds: benchmark_return (buy-and-hold of underlying), max_gross_exposure_pct,
        expectancy, best/worst_trade_pct, best/worst_trade_dollars, open_trade_pnl.
        """
        results: dict[str, float] = {}

        # Benchmark return: buy-and-hold of the underlying close prices.
        # This differs from total_return which is the strategy's equity return.
        if close is not None and len(close) >= 2 and close[0] > 0:  # noqa: PLR2004
            results["benchmark_return"] = float((close[-1] - close[0]) / close[0])
        elif len(equity_curve) >= 2 and equity_curve[0] > 0:  # noqa: PLR2004
            # Fallback: if close not provided, use equity curve (same as total_return)
            results["benchmark_return"] = float((equity_curve[-1] - equity_curve[0]) / equity_curve[0])
        else:
            results["benchmark_return"] = float("nan")

        # Max gross exposure: always 100% (all-in model) or 0% when flat.
        # For our all-in simulator this is always 100% if any trade was taken.
        has_trades = trade_pnls is not None and len(trade_pnls) > 0
        results["max_gross_exposure_pct"] = 100.0 if has_trades else 0.0

        # Expectancy: average PnL per trade (dollars)
        if trade_pnls is not None and len(trade_pnls) > 0:
            results["expectancy"] = float(np.mean(trade_pnls))
        else:
            results["expectancy"] = float("nan")

        # Best/worst trade (percentage return)
        if trade_records is not None and len(trade_records) > 0:
            return_pcts = trade_records["return_pct"]  # type: ignore[call-overload]
            results["best_trade_pct"] = float(np.max(return_pcts))
            results["worst_trade_pct"] = float(np.min(return_pcts))
        elif trade_pnls is not None and len(trade_pnls) > 0:
            # Fallback: use PnL as proxy (no return_pct available)
            results["best_trade_pct"] = float("nan")
            results["worst_trade_pct"] = float("nan")
        else:
            results["best_trade_pct"] = float("nan")
            results["worst_trade_pct"] = float("nan")

        # Best/worst trade (dollar PnL)
        if trade_pnls is not None and len(trade_pnls) > 0:
            results["best_trade_dollars"] = float(np.max(trade_pnls))
            results["worst_trade_dollars"] = float(np.min(trade_pnls))
        else:
            results["best_trade_dollars"] = float("nan")
            results["worst_trade_dollars"] = float("nan")

        # Open trade PnL: unrealized gain/loss if position held at end.
        # In our simulation, unclosed positions show as equity != cash.
        # We detect this from trade_records: if last trade has no exit, it's open.
        # For our all-in sim, open_trade_pnl = end_equity - start_equity - sum(closed_pnls)
        if len(equity_curve) > 0 and trade_pnls is not None:
            realized_total = float(np.sum(trade_pnls))
            total_equity_change = float(equity_curve[-1] - equity_curve[0])
            results["open_trade_pnl"] = total_equity_change - realized_total
        else:
            results["open_trade_pnl"] = 0.0

        return results

    def _compute_annualized_metrics(  # noqa: PLR0912
        self,
        equity_curve: NDArray[np.float64],
        trade_pnls: NDArray[np.float64] | None,
        bars_per_year: float,
    ) -> dict[str, float]:
        """Recompute annualized metrics with correct bar-size scaling.

        Uses bars_per_year (derived from bar_duration_minutes) instead of
        the hardcoded TRADING_DAYS_PER_YEAR=252 assumption.

        Overrides: sharpe, sortino, calmar, cagr, return_mean, return_volatility.
        """
        results: dict[str, float] = {}

        if len(equity_curve) < 2:  # noqa: PLR2004
            results["sharpe"] = float("nan")
            results["sortino"] = float("nan")
            results["calmar"] = float("nan")
            results["cagr"] = float("nan")
            results["return_mean"] = float("nan")
            results["return_volatility"] = float("nan")
            return results

        returns = _equity_returns(equity_curve)
        mean_return = float(np.mean(returns))

        std = _sample_std(returns)

        # Annualized mean return: per-bar mean * bars_per_year
        results["return_mean"] = mean_return * bars_per_year

        # Annualized volatility: per-bar std * sqrt(bars_per_year)
        if std == 0.0 or np.isnan(std):
            results["return_volatility"] = float("nan")
            results["sharpe"] = float("nan")
        else:
            results["return_volatility"] = std * np.sqrt(bars_per_year)
            results["sharpe"] = float(mean_return / std * np.sqrt(bars_per_year))

        # Sortino: annualized with correct scaling
        downside_returns = returns[returns < 0]
        if len(downside_returns) == 0:
            results["sortino"] = float("nan")
        else:
            downside_std = _sample_std(downside_returns)
            if downside_std == 0.0 or np.isnan(downside_std):
                results["sortino"] = float("nan")
            else:
                results["sortino"] = float(mean_return / downside_std * np.sqrt(bars_per_year))

        # Calmar: annualized return / abs(max drawdown)
        dd = max_drawdown(equity_curve, trade_pnls)
        if dd == 0.0:
            results["calmar"] = float("nan")
        else:
            total_ret = (equity_curve[-1] - equity_curve[0]) / equity_curve[0]
            n_periods = len(equity_curve) - 1
            annualized_ret = total_ret * (bars_per_year / n_periods)
            results["calmar"] = float(annualized_ret / abs(dd))

        # CAGR: (final/initial)^(bars_per_year/n_bars) - 1
        if equity_curve[0] <= 0.0:
            results["cagr"] = float("nan")
        else:
            total = equity_curve[-1] / equity_curve[0]
            if total <= 0.0:
                results["cagr"] = float("nan")
            else:
                n_periods = len(equity_curve) - 1
                results["cagr"] = float(total ** (bars_per_year / n_periods) - 1.0)

        return results

    def _compute_record_metrics(  # noqa: PLR0912
        self,
        equity_curve: NDArray[np.float64],
        trade_records: NDArray[Any],
        bar_duration_minutes: float,
    ) -> dict[str, float]:
        """Compute metrics that require structured trade records.

        Duration metrics are converted from bar counts to hours using
        bar_duration_minutes.
        """
        results: dict[str, float] = {}

        return_pcts = trade_records["return_pct"]  # type: ignore[call-overload]
        pnls = trade_records["pnl"]  # type: ignore[call-overload]
        durations = trade_records["duration_bars"]  # type: ignore[call-overload]

        minutes_per_bar = bar_duration_minutes
        hours_per_bar = minutes_per_bar / 60.0

        winners_mask = pnls > 0
        losers_mask = pnls < 0

        # Average win/loss percentages
        if np.any(winners_mask):
            results["avg_win_pct"] = float(np.mean(return_pcts[winners_mask]))
        else:
            results["avg_win_pct"] = float("nan")

        if np.any(losers_mask):
            results["avg_loss_pct"] = float(np.mean(return_pcts[losers_mask]))
        else:
            results["avg_loss_pct"] = float("nan")

        # Average winner/loser duration in hours
        if np.any(winners_mask):
            results["avg_winner_duration"] = float(np.mean(durations[winners_mask]) * hours_per_bar)
        else:
            results["avg_winner_duration"] = float("nan")

        if np.any(losers_mask):
            results["avg_loser_duration"] = float(np.mean(durations[losers_mask]) * hours_per_bar)
        else:
            results["avg_loser_duration"] = float("nan")

        # Time in market: sum of all trade durations / total bars * 100
        n_bars = len(equity_curve)
        if n_bars > 0:
            total_bars_in_market = int(np.sum(durations))
            results["time_in_market_pct"] = float(total_bars_in_market / n_bars * 100.0)
        else:
            results["time_in_market_pct"] = float("nan")

        # Per-trade return distribution (bar-size-independent)
        if len(return_pcts) > 0:
            results["trade_return_mean"] = float(np.mean(return_pcts))
            if len(return_pcts) > 1:
                with np.errstate(invalid="ignore"):
                    results["trade_return_volatility"] = float(np.std(return_pcts, ddof=1))
            else:
                results["trade_return_volatility"] = 0.0
        else:
            results["trade_return_mean"] = float("nan")
            results["trade_return_volatility"] = float("nan")

        return results

    def _compute_avg_drawdown_duration(
        self,
        equity_curve: NDArray[np.float64],
        bar_duration_minutes: float,
    ) -> tuple[float, float]:
        """Compute average and total drawdown duration in hours.

        Returns (avg_drawdown_duration_hours, total_time_in_drawdown_hours).
        Measures each continuous underwater period.
        """
        if len(equity_curve) < 2:  # noqa: PLR2004
            return float("nan"), float("nan")

        cumulative_max = np.maximum.accumulate(equity_curve)
        in_drawdown = equity_curve < cumulative_max

        # Collect durations of each drawdown episode
        dd_durations: list[int] = []
        current_duration = 0
        for underwater in in_drawdown:
            if underwater:
                current_duration += 1
            elif current_duration > 0:
                dd_durations.append(current_duration)
                current_duration = 0
        # Handle trailing drawdown (never recovered)
        if current_duration > 0:
            dd_durations.append(current_duration)

        if not dd_durations:
            return 0.0, 0.0

        hours_per_bar = bar_duration_minutes / 60.0
        avg_hours = float(np.mean(dd_durations) * hours_per_bar)
        total_hours = float(np.sum(dd_durations) * hours_per_bar)
        return avg_hours, total_hours


# ── Stats Formatter ───────────────────────────────────────────────────────────

# Display order and formatting rules for the console stats table.
# Each entry: (display_label, metric_key, format_spec)
# format_spec: "pct" = multiply by 100 and append %, "dollars" = prepend $,
#              "count" = integer, "ratio" = 4 decimal places, "hours" = append h.
_STATS_DISPLAY_ORDER: list[tuple[str, str, str]] = [
    ("Start Value", "start_equity", "dollars"),
    ("End Value", "end_equity", "dollars"),
    ("Total Return [%]", "total_return", "pct"),
    ("Benchmark Return [%]", "benchmark_return", "pct"),
    ("CAGR [%]", "cagr", "pct"),
    ("Max Gross Exposure [%]", "max_gross_exposure_pct", "raw"),
    ("", "", ""),  # separator
    ("Sharpe Ratio", "sharpe", "ratio"),
    ("Sortino Ratio", "sortino", "ratio"),
    ("Calmar Ratio", "calmar", "ratio"),
    ("", "", ""),  # separator
    ("Max Drawdown [%]", "max_drawdown", "pct"),
    ("Avg Drawdown [%]", "avg_drawdown", "pct"),
    ("Max Drawdown Duration", "max_drawdown_duration", "hours"),
    ("Avg Drawdown Duration", "avg_drawdown_duration", "hours"),
    ("Total Time in Drawdown", "total_time_in_drawdown_hours", "hours"),
    ("", "", ""),  # separator
    ("Total Trades", "num_trades", "count"),
    ("Win Rate [%]", "win_rate", "pct"),
    ("Profit Factor", "profit_factor", "ratio"),
    ("Expectancy [$]", "expectancy", "dollars"),
    ("", "", ""),  # separator
    ("Best Trade [%]", "best_trade_pct", "raw"),
    ("Worst Trade [%]", "worst_trade_pct", "raw"),
    ("Best Trade [$]", "best_trade_dollars", "dollars"),
    ("Worst Trade [$]", "worst_trade_dollars", "dollars"),
    ("Avg Win [%]", "avg_win_pct", "raw"),
    ("Avg Loss [%]", "avg_loss_pct", "raw"),
    ("Avg Win [$]", "avg_win_dollars", "dollars"),
    ("Avg Loss [$]", "avg_loss_dollars", "dollars"),
    ("", "", ""),  # separator
    ("Avg Winner Duration", "avg_winner_duration", "hours"),
    ("Avg Loser Duration", "avg_loser_duration", "hours"),
    ("Time in Market [%]", "time_in_market_pct", "raw"),
    ("", "", ""),  # separator
    ("Return Mean (ann.)", "return_mean", "ratio"),
    ("Return Volatility (ann.)", "return_volatility", "ratio"),
    ("Open Trade PnL [$]", "open_trade_pnl", "dollars"),
]


def _format_value(value: float | None, fmt: str) -> str:  # noqa: PLR0911
    """Format a single metric value for display."""
    if value is None:
        return "-"
    if isinstance(value, float) and (np.isnan(value) or np.isinf(value)):
        return "-"

    if fmt == "pct":
        return f"{value * 100.0:>10.4f}%"
    if fmt == "dollars":
        return f"${value:>12,.2f}"
    if fmt == "count":
        return f"{int(value):>10d}"
    if fmt == "ratio":
        return f"{value:>10.4f}"
    if fmt == "hours":
        return f"{value:>10.2f}h"
    # "raw" — already in display units (percentages, etc.)
    return f"{value:>10.4f}"


def format_stats(
    metrics: Mapping[str, float | None],
    title: str = "Performance Summary",
) -> str:
    """Format a metrics dictionary into a vectorbt-style aligned stats table.

    Parameters
    ----------
    metrics:
        Dictionary of metric name → value, as returned by MetricsCalculator.compute_all().
    title:
        Header line printed above the stats table.

    Returns
    -------
    str
        Multi-line formatted string ready for logging or printing.
    """
    lines: list[str] = []
    lines.append(f"{'─' * 50}")
    lines.append(f" {title}")
    lines.append(f"{'─' * 50}")

    for label, key, fmt in _STATS_DISPLAY_ORDER:
        if label == "":
            lines.append("")
            continue
        value = metrics.get(key)
        formatted = _format_value(value, fmt)
        lines.append(f"  {label:<28s} {formatted}")

    lines.append(f"{'─' * 50}")
    return "\n".join(lines)
