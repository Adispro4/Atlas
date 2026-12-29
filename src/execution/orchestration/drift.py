"""Live drift analysis engine (DR-01 through DR-08).

Compares a strategy's real-time execution performance against its
backtest baseline metrics from the Strategy Registry DB.  Computes
metrics over dual time windows (rolling + since-inception) and
triggers escalating interventions (warn, pause, flatten) when sigma
deviation thresholds are breached.

Thread boundary: all operations run in the asyncio event loop thread.
No ``threading.Lock`` is used.  Heavy computation (>500 trades) is
offloaded via ``asyncio.to_thread()``.

Import constraint (architecture.md S4): this module MUST NOT import
from ``src.backtest``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import numpy as np


if TYPE_CHECKING:
    from numpy.typing import NDArray

    from src.core.context import LiveContext
    from src.core.types import NotifierProtocol
    from src.execution.orchestration.capital import CapitalAllocator
    from src.execution.orders.execution import ExecutionManager
    from src.execution.state.state import StatePersistence


logger = logging.getLogger(__name__)

_STRATEGY_DOMAIN: dict[str, str] = {"domain": "[STRATEGY.EXEC]"}
"""Extra dict passed to every logger call for domain tagging."""

# ── Module-level constants ───────────────────────────────────────────────

_VALID_METRIC_NAMES: frozenset[str] = frozenset(
    {
        "sharpe",
        "sortino",
        "calmar",
        "max_drawdown",
        "win_rate",
        "profit_factor",
        "avg_return_per_trade",
        "num_trades",
        "slippage",
    }
)
"""The 9 recognised metric names for drift tracking and escalation."""

_HIGHER_IS_WORSE: frozenset[str] = frozenset({"max_drawdown", "slippage"})
"""Metrics where a higher absolute value indicates worse performance.

For these, sigma deviation is ``(abs(live) - abs(baseline)) / std``
rather than ``(baseline - live) / std``.
"""

_SEVERITY_MAP: dict[str, str] = {
    "warn": "WARNING",
    "pause": "HIGH",
    "flatten": "CRITICAL",
}
"""Maps escalation tier names to ``risk_events`` severity values.

Matches ``execution_live.md`` S14 alerting severity routing.
"""

_SUB_PERIOD_TRADES: int = 5
"""Number of trades per non-overlapping sub-period for rolling
metric variability computation (Req 3.4).

Each sub-period contains exactly this many consecutive trades,
regardless of the calendar time they span.
"""

_MIN_SUB_PERIODS: int = 4
"""Minimum number of sub-periods required for sigma comparison.

If fewer than ``_MIN_SUB_PERIODS`` sub-periods exist in the rolling
window, sigma comparison is skipped and only absolute thresholds
apply (Req 3.4).
"""

_MIN_POINTS_FOR_METRIC: int = 2
"""Minimum number of data points required for metric computation.

Equity-curve-based metrics (Sharpe, Sortino, Calmar) require at
least 2 points to compute returns.  ``_sample_std`` also requires
at least 2 observations for ``ddof=1``.
"""


# ── Pure metric functions (numpy-only, stateless, no I/O) ────────────────

_NAN: float = float("nan")


def _sample_std(values: NDArray[np.float64]) -> float:
    """Sample standard deviation with ``ddof=1``.

    Returns ``NaN`` for fewer than 2 observations.
    """
    if len(values) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    return float(np.std(values, ddof=1))


def drift_sharpe_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,  # noqa: ARG001
    bars_per_year: float,
) -> float:
    """Annualized Sharpe ratio from equity curve returns.

    ``mean(returns) / std(returns) * sqrt(bars_per_year)``

    Returns ``NaN`` if fewer than 2 equity points or if ``std == 0``.
    The ``trade_pnls`` parameter is unused (present for dispatch dict
    signature uniformity).
    """
    if len(equity_curve) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    returns = np.diff(equity_curve) / equity_curve[:-1]
    if len(returns) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    std = float(np.std(returns, ddof=1))
    if std == 0.0 or math.isnan(std):
        return _NAN
    mean_ret = float(np.mean(returns))
    return mean_ret / std * math.sqrt(bars_per_year)


def drift_sortino_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,  # noqa: ARG001
    bars_per_year: float,
) -> float:
    """Annualized Sortino ratio (downside deviation denominator).

    Same as Sharpe but denominator uses std of negative returns only.
    Returns ``NaN`` if fewer than 2 equity points or no downside returns.
    """
    if len(equity_curve) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    returns = np.diff(equity_curve) / equity_curve[:-1]
    downside = returns[returns < 0.0]
    if len(downside) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    downside_std = float(np.std(downside, ddof=1))
    if downside_std == 0.0 or math.isnan(downside_std):
        return _NAN
    mean_ret = float(np.mean(returns))
    return mean_ret / downside_std * math.sqrt(bars_per_year)


def drift_calmar_ratio(
    equity_curve: NDArray[np.float64],
    trade_pnls: NDArray[np.float64] | None,  # noqa: ARG001
    bars_per_year: float,
) -> float:
    """Calmar ratio: ``annualized_return / abs(max_drawdown)``.

    Returns ``NaN`` if max drawdown is 0 or fewer than 2 points.
    """
    if len(equity_curve) < _MIN_POINTS_FOR_METRIC:
        return _NAN
    total_return = (equity_curve[-1] / equity_curve[0]) - 1.0
    n_periods = len(equity_curve) - 1
    annualized_return = total_return * (bars_per_year / n_periods)
    dd = drift_max_drawdown(equity_curve)
    if math.isnan(dd) or dd == 0.0:
        return _NAN
    return annualized_return / abs(dd)


def drift_max_drawdown(
    equity_curve: NDArray[np.float64],
) -> float:
    """Peak-to-trough percentage decline (non-positive value).

    Returns ``NaN`` if the equity curve is empty.
    """
    if len(equity_curve) == 0:
        return _NAN
    running_max = np.maximum.accumulate(equity_curve)
    drawdowns = (equity_curve - running_max) / running_max
    return float(np.min(drawdowns))


def drift_win_rate(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Fraction of positive trades.

    Returns ``NaN`` if the array is empty.
    """
    if len(trade_pnls) == 0:
        return _NAN
    return float(np.sum(trade_pnls > 0.0) / len(trade_pnls))


def drift_profit_factor(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Gross profits / abs(gross losses).

    Returns ``NaN`` if there are no losing trades or the array is empty.
    """
    if len(trade_pnls) == 0:
        return _NAN
    profits = trade_pnls[trade_pnls > 0.0]
    losses = trade_pnls[trade_pnls < 0.0]
    if len(losses) == 0:
        return _NAN
    gross_profit = float(np.sum(profits))
    gross_loss = float(np.sum(losses))
    return gross_profit / abs(gross_loss)


def drift_avg_return_per_trade(
    trade_pnls: NDArray[np.float64],
) -> float:
    """Mean of trade PnL array.

    Returns ``NaN`` if the array is empty.
    """
    if len(trade_pnls) == 0:
        return _NAN
    return float(np.mean(trade_pnls))


# ── Helper functions ─────────────────────────────────────────────────────


def _compute_bars_per_year(
    bar_size: str | None,
    strategy_timeframe: str,
    has_bar_size: bool,
) -> float:
    """Derive annualization factor from bar size or strategy timeframe.

    Uses ``BAR_SIZE_MINUTES`` from ``src.core.const`` for the lookup.
    Formula: ``(390.0 / bar_duration_minutes) * 252``.
    For ``"1 day"``: returns ``252.0``.

    When ``has_bar_size`` is ``False``, falls back to
    ``strategy_timeframe`` for the lookup.
    """
    from src.core.const import BAR_SIZE_MINUTES, RTH_MINUTES_PER_DAY

    key = bar_size if has_bar_size and bar_size is not None else strategy_timeframe
    minutes = BAR_SIZE_MINUTES.get(key, 5.0)

    if minutes >= RTH_MINUTES_PER_DAY:
        return 252.0

    return (RTH_MINUTES_PER_DAY / minutes) * 252.0


def _compute_slippage_bps(
    fill_price: float,
    signal_price: float,
) -> float | None:
    """Compute execution slippage in basis points.

    ``abs(fill_price - signal_price) / signal_price * 10000``

    Returns ``None`` if ``signal_price <= 0``.
    """
    if signal_price <= 0.0:
        return None
    return abs(fill_price - signal_price) / signal_price * 10_000.0


# ── Frozen dataclasses (dashboard API types) ─────────────────────────────


@dataclass(frozen=True)
class SlippageStats:
    """Distribution statistics for execution slippage in basis points.

    Fields are ``NaN`` when ``count < 5`` (insufficient sample).
    """

    mean_bps: float
    median_bps: float
    p95_bps: float
    max_bps: float
    count: int


@dataclass(frozen=True)
class MetricDeviation:
    """Per-metric comparison of live value against baseline.

    ``sigma_deviation`` is ``None`` when sigma comparison was skipped
    (e.g. rolling_metric_std is zero/NaN or insufficient sub-periods).
    ``absolute_breach`` is ``None`` when no absolute threshold was
    breached, otherwise the tier name (``"warn"``, ``"pause"``, or
    ``"flatten"``).
    """

    metric_name: str
    live_value: float
    baseline_value: float
    sigma_deviation: float | None
    absolute_breach: str | None


@dataclass(frozen=True)
class DriftEvaluation:
    """Complete result of a single drift evaluation cycle.

    One instance is produced per (strategy, window_type) pair per
    evaluation.  Persisted to ``drift_evaluations`` in audit.sqlite.
    """

    strategy_name: str
    evaluation_timestamp: str
    evaluation_type: str
    window_type: str
    metrics: dict[str, float]
    baseline: dict[str, float]
    deviations: list[MetricDeviation]
    escalation_tier: str
    worst_metric: str
    worst_sigma: float
    slippage: SlippageStats
    regime_context: str | None


@dataclass(frozen=True)
class DriftStrategyState:
    """Current drift state snapshot for a single strategy.

    Returned by ``DriftMonitor.get_strategy_drift_state()`` for
    dashboard consumption (Feature 6.2).
    """

    strategy_name: str
    latest_evaluation: DriftEvaluation | None
    current_tier: str
    baseline_metrics: dict[str, float]
    rolling_metrics: dict[str, float]
    inception_metrics: dict[str, float]
    slippage: SlippageStats
    last_evaluation_at: str | None


@dataclass(frozen=True)
class DriftAggregate:
    """Aggregate drift status across all monitored strategies.

    ``tier_counts`` values sum to total number of monitored strategies.
    Returned by ``DriftMonitor.get_aggregate_drift_state()``.
    """

    tier_counts: dict[str, int]
    warn_strategies: list[str]
    pause_strategies: list[str]
    flatten_strategies: list[str]


# ── Private resolved config dataclass ─────────────────────────────────


@dataclass(frozen=True)
class _ResolvedDriftConfig:
    """Resolved drift configuration for a specific strategy.

    Per-strategy overrides merged with global config.  Used internally
    by ``DriftMonitor`` — not part of the public API.
    """

    sigma_warn: float
    sigma_pause: float
    sigma_flatten: float
    tracked_metrics: list[str]
    escalation_metrics: list[str]
    absolute_thresholds: dict[str, dict[str, float]]
    slippage_scalar: str


# ── DriftMonitor class ────────────────────────────────────────────────────


class DriftMonitor:
    """Live drift analysis engine (DR-01 through DR-08).

    Computes live performance metrics, compares against backtest baselines,
    triggers escalating interventions.  Runs entirely in the asyncio thread.

    All dependencies are constructor-injected for testability.  The
    constructor performs no I/O.
    """

    def __init__(
        self,
        context: LiveContext,
        state_persistence: StatePersistence,
        execution_manager: ExecutionManager,
        capital_allocator: CapitalAllocator,
        dispatcher: object,
        notifier: NotifierProtocol | None = None,
    ) -> None:
        self._context = context
        self._state_persistence = state_persistence
        self._execution_manager = execution_manager
        self._capital_allocator = capital_allocator
        self._dispatcher = dispatcher
        self._notifier = notifier

        # Baseline cache: strategy_name → oos_metrics dict (or None if unavailable)
        self._baselines: dict[str, dict[str, float] | None] = {}

        # Per-strategy slippage observations: strategy_name → [(trade_time_iso, bps)]
        self._slippage_observations: dict[str, list[tuple[str, float]]] = {}

        # Dashboard state: strategy_name → last known escalation tier
        self._last_eval_tiers: dict[str, str] = {}

        # Latest evaluation per strategy (for dashboard API)
        self._latest_evaluations: dict[str, DriftEvaluation] = {}

        # Latest inception-window evaluation per strategy (for dashboard API)
        self._latest_inception_evaluations: dict[str, DriftEvaluation] = {}

    def load_baseline(self, strategy_name: str) -> dict[str, float] | None:
        """Load OOS baseline metrics from Strategy Registry DB.

        Opens a read-only connection per call (no persistent connection
        to the research DB from the live process).  Caches the result
        in ``self._baselines``.  On reactivation (called again for the
        same strategy), refreshes the cache from DB.

        Returns ``None`` and logs WARNING if: no row, NULL metrics_json,
        malformed JSON, or missing ``oos_metrics`` key.  For partial
        metrics (some keys present, some absent), returns the dict of
        available keys and logs DEBUG for each missing key.
        """
        result = self._fetch_oos_metrics(strategy_name)
        self._baselines[strategy_name] = result
        return result

    def _fetch_oos_metrics(self, strategy_name: str) -> dict[str, float] | None:
        """Fetch and parse OOS metrics from the Strategy Registry DB."""
        metrics_json_raw = self._query_registry_metrics_json(strategy_name)
        if metrics_json_raw is None:
            return None

        oos_dict = self._parse_oos_metrics(strategy_name, metrics_json_raw)
        if oos_dict is None:
            return None

        # Check for expected metric keys (partial metrics allowed)
        expected_keys = {
            "sharpe",
            "sortino",
            "calmar",
            "max_drawdown",
            "win_rate",
            "profit_factor",
            "avg_return_per_trade",
            "num_trades",
        }
        result: dict[str, float] = {}
        for key in expected_keys:
            if key in oos_dict and oos_dict[key] is not None:
                result[key] = float(oos_dict[key])
            else:
                logger.debug(
                    "Missing baseline metric '%s' for strategy '%s'",
                    key,
                    strategy_name,
                    extra=_STRATEGY_DOMAIN,
                )

        return result

    def _query_registry_metrics_json(self, strategy_name: str) -> str | None:
        """Query strategy_registry.sqlite for the raw metrics_json string."""
        registry_path = self._context.config.storage.strategy_registry_db

        try:
            conn = sqlite3.connect(registry_path)
            try:
                row = conn.execute(
                    "SELECT metrics_json FROM strategies WHERE strategy_name = ?",
                    (strategy_name,),
                ).fetchone()
            finally:
                conn.close()
        except (sqlite3.Error, OSError) as exc:
            logger.warning(
                "Failed to read baseline for '%s' from registry DB: %s",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        if row is None:
            logger.warning(
                "No registry entry for strategy '%s' — operating in observation-only mode",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        if row[0] is None:
            logger.warning(
                "NULL metrics_json for strategy '%s' — operating in observation-only mode",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        return str(row[0])

    def _parse_oos_metrics(self, strategy_name: str, raw_json: str) -> dict[str, object] | None:
        """Parse raw metrics_json and extract the oos_metrics dict."""
        try:
            parsed = json.loads(raw_json)
        except (json.JSONDecodeError, TypeError) as exc:
            logger.warning(
                "Malformed metrics_json for strategy '%s': %s — operating in observation-only mode",
                strategy_name,
                exc,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        if not isinstance(parsed, dict) or "oos_metrics" not in parsed:
            logger.warning(
                "Missing 'oos_metrics' key in metrics_json for strategy '%s' — operating in observation-only mode",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        oos_metrics = parsed["oos_metrics"]
        if not isinstance(oos_metrics, dict):
            logger.warning(
                "'oos_metrics' is not a dict for strategy '%s' — operating in observation-only mode",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        return oos_metrics

    # ── Config resolution and trade querying (Layer 4, Task 7.2) ─────

    def _resolve_config(self, strategy_name: str) -> _ResolvedDriftConfig:
        """Resolve drift config for a strategy using override hierarchy.

        Resolution: per-strategy override -> global config -> hardcoded defaults.
        Each field is resolved independently.
        """
        drift_cfg = self._context.config.drift
        override = drift_cfg.per_strategy_overrides.get(strategy_name)

        sigma_warn = (
            override.sigma_warn if override is not None and override.sigma_warn is not None else drift_cfg.sigma_warn
        )
        sigma_pause = (
            override.sigma_pause if override is not None and override.sigma_pause is not None else drift_cfg.sigma_pause
        )
        sigma_flatten = (
            override.sigma_flatten
            if override is not None and override.sigma_flatten is not None
            else drift_cfg.sigma_flatten
        )
        tracked_metrics = (
            list(override.tracked_metrics)
            if override is not None and override.tracked_metrics is not None
            else list(drift_cfg.tracked_metrics)
        )
        escalation_metrics = (
            list(override.escalation_metrics)
            if override is not None and override.escalation_metrics is not None
            else list(drift_cfg.escalation_metrics)
        )
        absolute_thresholds = (
            dict(override.absolute_thresholds)
            if override is not None and override.absolute_thresholds is not None
            else dict(drift_cfg.absolute_thresholds)
        )

        return _ResolvedDriftConfig(
            sigma_warn=sigma_warn,
            sigma_pause=sigma_pause,
            sigma_flatten=sigma_flatten,
            tracked_metrics=tracked_metrics,
            escalation_metrics=escalation_metrics,
            absolute_thresholds=absolute_thresholds,
            slippage_scalar=drift_cfg.slippage_scalar,
        )

    def _query_trades(
        self,
        strategy_name: str,
        since: datetime | None,
        until: datetime,
    ) -> list[tuple[str, float, float]]:
        """Query strategy trades, returning (trade_time, fill_price, realized_pnl_delta).

        Delegates to ``StatePersistence.get_strategy_trades()`` which
        returns 4-tuples ``(trade_time, symbol, fill_price, pnl_delta)``.
        This method strips the ``symbol`` field since drift evaluation
        operates per-strategy, not per-symbol.
        """
        since_iso = since.isoformat() if since is not None else None
        until_iso = until.isoformat()

        raw_trades = self._state_persistence.get_strategy_trades(
            strategy_name,
            since=since_iso,
            until=until_iso,
        )

        # Strip symbol (index 1) from 4-tuples → 3-tuples
        return [(t[0], t[2], t[3]) for t in raw_trades]

    # ── Equity curve, metric computation, slippage (Layer 4, Task 7.3) ─

    def _build_equity_curve(
        self,
        trades: list[tuple[str, float, float]],
        starting_equity: float,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Build cumulative equity curve and trade PnL array from trades.

        ``equity_curve[0] = starting_equity``, then each subsequent point
        is ``starting_equity + sum(realized_pnl_delta[0:i])``.

        Uses ``to_execution_decimal()`` for PnL summation boundary, then
        converts the final curve to ``np.float64`` for metric computation.

        Returns
        -------
        tuple[NDArray[np.float64], NDArray[np.float64]]
            ``(equity_curve, trade_pnls)`` — equity_curve has
            ``len(trades) + 1`` points; trade_pnls has ``len(trades)``.
        """

        from src.core.precision import to_execution_decimal

        if not trades:
            return (
                np.array([starting_equity], dtype=np.float64),
                np.array([], dtype=np.float64),
            )

        # Accumulate PnL via Decimal for monetary precision
        starting_dec = to_execution_decimal(starting_equity)
        cumulative = starting_dec
        equity_points: list[float] = [float(starting_dec)]
        pnl_values: list[float] = []

        for _trade_time, _fill_price, realized_pnl_delta in trades:
            delta_dec = to_execution_decimal(realized_pnl_delta)
            cumulative += delta_dec
            equity_points.append(float(cumulative))
            pnl_values.append(realized_pnl_delta)

        return (
            np.array(equity_points, dtype=np.float64),
            np.array(pnl_values, dtype=np.float64),
        )

    def _compute_metrics(
        self,
        equity_curve: np.ndarray,
        trade_pnls: np.ndarray,
        bars_per_year: float,
        tracked_metrics: list[str],
    ) -> dict[str, float]:
        """Compute all tracked metrics via dispatch dict.

        ``num_trades`` and ``slippage`` are special-cased (not dispatched
        through the 7 metric functions).  ``num_trades`` is a direct
        ``len(trade_pnls)`` count.  ``slippage`` uses the slippage scalar
        from the resolved config (mean or median from ``SlippageStats``).
        """
        # Dispatch dict for the 7 standard metric functions
        dispatch: dict[str, object] = {
            "sharpe": drift_sharpe_ratio,
            "sortino": drift_sortino_ratio,
            "calmar": drift_calmar_ratio,
            "max_drawdown": drift_max_drawdown,
            "win_rate": drift_win_rate,
            "profit_factor": drift_profit_factor,
            "avg_return_per_trade": drift_avg_return_per_trade,
        }

        result: dict[str, float] = {}

        for metric_name in tracked_metrics:
            if metric_name == "num_trades":
                result["num_trades"] = float(len(trade_pnls))
                continue

            if metric_name == "slippage":
                # Slippage handled externally via SlippageStats — placeholder NaN
                result["slippage"] = _NAN
                continue

            func = dispatch.get(metric_name)
            if func is None:
                logger.warning(
                    "Unknown metric '%s' in tracked_metrics — skipping",
                    metric_name,
                    extra=_STRATEGY_DOMAIN,
                )
                continue

            # Equity-curve metrics take (equity_curve, trade_pnls, bars_per_year)
            # Trade-PnL metrics take only (trade_pnls)
            if metric_name in {"win_rate", "profit_factor", "avg_return_per_trade"}:
                result[metric_name] = func(trade_pnls)
            elif metric_name == "max_drawdown":
                result[metric_name] = func(equity_curve)
            else:
                result[metric_name] = func(equity_curve, trade_pnls, bars_per_year)

        return result

    def record_slippage(
        self,
        strategy_name: str,
        fill_price: float,
        signal_price: float,
        trade_time: str,
    ) -> None:
        """Record a slippage observation for a strategy fill.

        Computes slippage in basis points via ``_compute_slippage_bps()``.
        Skips if the computation returns ``None`` (invalid signal price)
        and logs WARNING.
        """
        bps = _compute_slippage_bps(fill_price, signal_price)
        if bps is None:
            logger.warning(
                "Invalid signal_price=%.6f for strategy '%s' symbol fill at %.6f — skipping slippage recording",
                signal_price,
                strategy_name,
                fill_price,
                extra=_STRATEGY_DOMAIN,
            )
            return

        if strategy_name not in self._slippage_observations:
            self._slippage_observations[strategy_name] = []
        self._slippage_observations[strategy_name].append((trade_time, bps))

    # ── Sigma deviation and escalation (Layer 4, Task 7.4) ───────────

    def _compute_sigma_deviation(
        self,
        metric_name: str,
        live_value: float,
        baseline_value: float,
        rolling_metric_std: float,
    ) -> float | None:
        """Compute sigma deviation of a live metric from its baseline.

        Direction-aware:
        - Lower-is-worse (sharpe, sortino, calmar, win_rate, profit_factor,
          avg_return_per_trade): ``(baseline - live) / std``
        - Higher-abs-is-worse (max_drawdown): ``(abs(live) - abs(baseline)) / std``
        - Higher-is-worse (slippage): ``(live - baseline) / std``
          where baseline is from ``backtest.default_slippage_bps``.

        Returns ``None`` if std is 0, NaN, or undefined.
        """
        if rolling_metric_std == 0.0 or math.isnan(rolling_metric_std):
            return None

        if metric_name == "max_drawdown":
            return (abs(live_value) - abs(baseline_value)) / rolling_metric_std

        if metric_name == "slippage":
            return (live_value - baseline_value) / rolling_metric_std

        # Lower-is-worse: positive sigma means live is worse than baseline
        return (baseline_value - live_value) / rolling_metric_std

    def _compute_rolling_metric_variability(
        self,
        trades: list[tuple[str, float, float]],
        starting_equity: float,
        bars_per_year: float,
        metric_name: str,
    ) -> float:
        """Compute metric std over non-overlapping sub-periods.

        Splits trades into chunks of ``_SUB_PERIOD_TRADES`` trades
        (5 by default), computes the metric for each sub-period's equity
        curve, and returns ``_sample_std()`` of the sub-period values.

        Returns ``NaN`` if fewer than ``_MIN_SUB_PERIODS`` (4) sub-periods.
        """
        if len(trades) < _SUB_PERIOD_TRADES * _MIN_SUB_PERIODS:
            return _NAN

        # Split trades into sub-period chunks
        chunk_size = _SUB_PERIOD_TRADES
        sub_period_values: list[float] = []
        cumulative_equity = starting_equity

        for i in range(0, len(trades), chunk_size):
            chunk = trades[i : i + chunk_size]
            if len(chunk) < chunk_size:
                break  # Discard incomplete final chunk

            # Build equity curve for this sub-period
            equity_curve, trade_pnls = self._build_equity_curve(chunk, cumulative_equity)

            # Compute the metric for this sub-period
            if metric_name in {"win_rate", "profit_factor", "avg_return_per_trade"}:
                dispatch_trade_pnl: dict[str, object] = {
                    "win_rate": drift_win_rate,
                    "profit_factor": drift_profit_factor,
                    "avg_return_per_trade": drift_avg_return_per_trade,
                }
                func = dispatch_trade_pnl[metric_name]
                value = func(trade_pnls)
            elif metric_name == "max_drawdown":
                value = drift_max_drawdown(equity_curve)
            elif metric_name in {"sharpe", "sortino", "calmar"}:
                dispatch_curve: dict[str, object] = {
                    "sharpe": drift_sharpe_ratio,
                    "sortino": drift_sortino_ratio,
                    "calmar": drift_calmar_ratio,
                }
                func = dispatch_curve[metric_name]
                value = func(equity_curve, trade_pnls, bars_per_year)
            elif metric_name == "slippage":
                # Slippage variability uses per-sub-period mean slippage
                value = _NAN  # Handled externally if needed
            else:
                value = _NAN

            if not math.isnan(value):
                sub_period_values.append(value)

            # Advance cumulative equity for next sub-period
            if len(equity_curve) > 0:
                cumulative_equity = float(equity_curve[-1])

        if len(sub_period_values) < _MIN_SUB_PERIODS:
            return _NAN

        return _sample_std(np.array(sub_period_values, dtype=np.float64))

    def _determine_escalation_tier(
        self,
        sigma_deviations: dict[str, float | None],
        live_metrics: dict[str, float],
        config: _ResolvedDriftConfig,
    ) -> tuple[str, str, float, dict[str, str | None]]:
        """Determine the worst escalation tier across all escalation metrics.

        Checks both sigma-based and absolute thresholds.  Highest tier
        wins.  Returns ``(tier, worst_metric_name, worst_deviation,
        absolute_breaches)`` where ``absolute_breaches`` maps metric
        name → tier name for each metric that breached an absolute
        threshold, or ``None`` for those that did not.
        """
        tier_order = {"none": 0, "warn": 1, "pause": 2, "flatten": 3}
        worst_tier = "none"
        worst_metric = ""
        worst_deviation = _NAN
        absolute_breaches: dict[str, str | None] = {}

        for metric_name in config.escalation_metrics:
            # ── Sigma-based check ────────────────────────────────────
            sigma = sigma_deviations.get(metric_name)
            if sigma is not None and not math.isnan(sigma):
                tier = self._sigma_to_tier(sigma, config)
                if tier_order.get(tier, 0) > tier_order.get(worst_tier, 0):
                    worst_tier = tier
                    worst_metric = metric_name
                    worst_deviation = sigma

            # ── Absolute threshold check ─────────────────────────────
            abs_thresholds = config.absolute_thresholds.get(metric_name)
            abs_tier = "none"
            if abs_thresholds is not None:
                live_val = live_metrics.get(metric_name)
                if live_val is not None and not math.isnan(live_val):
                    abs_tier = self._absolute_to_tier(metric_name, live_val, abs_thresholds)
                    if tier_order.get(abs_tier, 0) > tier_order.get(worst_tier, 0):
                        worst_tier = abs_tier
                        worst_metric = metric_name
                        worst_deviation = sigma if sigma is not None else _NAN

            absolute_breaches[metric_name] = abs_tier if abs_tier != "none" else None

        return (worst_tier, worst_metric, worst_deviation, absolute_breaches)

    @staticmethod
    def _sigma_to_tier(sigma: float, config: _ResolvedDriftConfig) -> str:
        """Map a sigma deviation value to an escalation tier."""
        if sigma >= config.sigma_flatten:
            return "flatten"
        if sigma >= config.sigma_pause:
            return "pause"
        if sigma >= config.sigma_warn:
            return "warn"
        return "none"

    @staticmethod
    def _absolute_to_tier(
        metric_name: str,
        live_value: float,
        thresholds: dict[str, float],
    ) -> str:
        """Map a live metric value to an escalation tier via absolute thresholds.

        For higher-is-worse metrics (max_drawdown, slippage): breach if
        ``abs(live) > abs(ceiling_*)``.  For lower-is-worse: breach if
        ``live < floor_*``.  Checks tiers in descending severity order.
        """
        if metric_name in _HIGHER_IS_WORSE:
            return DriftMonitor._check_ceiling_thresholds(live_value, thresholds)
        return DriftMonitor._check_floor_thresholds(live_value, thresholds)

    @staticmethod
    def _check_ceiling_thresholds(live_value: float, thresholds: dict[str, float]) -> str:
        """Check ceiling-based absolute thresholds (higher-is-worse metrics)."""
        ceiling = thresholds.get("ceiling")
        if ceiling is not None and abs(live_value) > abs(ceiling):
            return "flatten"
        ceiling_pause = thresholds.get("ceiling_pause")
        if ceiling_pause is not None and abs(live_value) > abs(ceiling_pause):
            return "pause"
        ceiling_warn = thresholds.get("ceiling_warn")
        if ceiling_warn is not None and abs(live_value) > abs(ceiling_warn):
            return "warn"
        return "none"

    @staticmethod
    def _check_floor_thresholds(live_value: float, thresholds: dict[str, float]) -> str:
        """Check floor-based absolute thresholds (lower-is-worse metrics)."""
        floor = thresholds.get("floor")
        if floor is not None and live_value < floor:
            return "flatten"
        floor_pause = thresholds.get("floor_pause")
        if floor_pause is not None and live_value < floor_pause:
            return "pause"
        floor_warn = thresholds.get("floor_warn")
        if floor_warn is not None and live_value < floor_warn:
            return "warn"
        return "none"

    # ── Evaluation orchestration (Layer 5, Task 9.1) ─────────────────

    def evaluate_strategy(
        self,
        strategy_name: str,
        evaluation_type: str = "eod",
    ) -> DriftEvaluation | None:
        """Full evaluation cycle for one strategy.

        Computes metrics for any strategy in a recognised lifecycle state.
        Triggers escalation actions ONLY when state is ``"active"``.
        On any unexpected exception: logs ERROR, returns ``None``.

        Parameters
        ----------
        evaluation_type
            ``"eod"`` (default) or ``"intraday"`` — recorded in
            the ``drift_evaluations`` audit table.
        """
        try:
            return self._evaluate_strategy_inner(strategy_name, evaluation_type)
        except Exception:
            logger.error(
                "Unexpected error evaluating strategy '%s'",
                strategy_name,
                exc_info=True,
                extra=_STRATEGY_DOMAIN,
            )
            return None

    def _evaluate_strategy_inner(
        self,
        strategy_name: str,
        evaluation_type: str = "eod",
    ) -> DriftEvaluation | None:
        """Inner evaluation logic — separated to keep the outer try/except clean.

        Computes metrics over both rolling and since-inception windows (DR-01).
        Persists one record per qualifying window.  The worst escalation tier
        across both windows determines the action (Req 3.2, Property 8).
        Returns the rolling-window evaluation as the primary result.
        """
        # (a) Check strategy state
        try:
            state = self._state_persistence.get_state(strategy_name)
        except KeyError:
            logger.warning(
                "Strategy '%s' not registered — skipping drift evaluation",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return None

        is_active = state == "active"

        # (b) Load baseline (may be None for observation-only)
        baseline = self.load_baseline(strategy_name)

        # (c) Get starting equity
        starting_equity = self._get_starting_equity(strategy_name)

        # (d) Resolve config
        config = self._resolve_config(strategy_name)

        # (e) Compute bars_per_year from baseline bar_size metadata
        bars_per_year = self._get_bars_per_year(strategy_name)

        now = datetime.now(UTC)
        slippage_stats = self._build_slippage_stats(strategy_name)
        slippage_scalar = self._get_slippage_scalar(strategy_name, config)
        now_iso = now.isoformat()

        tier_order = {"none": 0, "warn": 1, "pause": 2, "flatten": 3}
        overall_tier = "none"
        overall_worst_metric = ""
        overall_worst_sigma = _NAN

        # ── Rolling window (Req 2.1) ─────────────────────────────────
        rolling_since = now - timedelta(days=self._context.config.drift.rolling_window_days)
        rolling_trades = self._query_trades(strategy_name, since=rolling_since, until=now)

        rolling_eval = self._evaluate_single_window(
            strategy_name=strategy_name,
            trades=rolling_trades,
            starting_equity=starting_equity,
            baseline=baseline,
            config=config,
            bars_per_year=bars_per_year,
            slippage_scalar=slippage_scalar,
            slippage_stats=slippage_stats,
            evaluation_type=evaluation_type,
            window_type="rolling",
            now_iso=now_iso,
        )

        if rolling_eval is not None:
            self._persist_evaluation(rolling_eval)
            if tier_order.get(rolling_eval.escalation_tier, 0) > tier_order.get(overall_tier, 0):
                overall_tier = rolling_eval.escalation_tier
                overall_worst_metric = rolling_eval.worst_metric
                overall_worst_sigma = rolling_eval.worst_sigma

        # ── Since-inception window (Req 2.1, DR-01) ──────────────────
        activated_at = self._state_persistence.get_activated_at(strategy_name)
        inception_eval: DriftEvaluation | None = None

        if activated_at is not None:
            try:
                inception_since = datetime.fromisoformat(activated_at)
            except (ValueError, TypeError):
                inception_since = None

            if inception_since is not None:
                inception_trades = self._query_trades(strategy_name, since=inception_since, until=now)

                inception_eval = self._evaluate_single_window(
                    strategy_name=strategy_name,
                    trades=inception_trades,
                    starting_equity=starting_equity,
                    baseline=baseline,
                    config=config,
                    bars_per_year=bars_per_year,
                    slippage_scalar=slippage_scalar,
                    slippage_stats=slippage_stats,
                    evaluation_type=evaluation_type,
                    window_type="inception",
                    now_iso=now_iso,
                )

                if inception_eval is not None:
                    self._persist_evaluation(inception_eval)
                    if tier_order.get(inception_eval.escalation_tier, 0) > tier_order.get(overall_tier, 0):
                        overall_tier = inception_eval.escalation_tier
                        overall_worst_metric = inception_eval.worst_metric
                        overall_worst_sigma = inception_eval.worst_sigma

        # ── Dashboard state update ────────────────────────────────────
        self._last_eval_tiers[strategy_name] = overall_tier
        if rolling_eval is not None:
            self._latest_evaluations[strategy_name] = rolling_eval
        if inception_eval is not None:
            self._latest_inception_evaluations[strategy_name] = inception_eval

        # ── Escalation actions (only for active strategies, worst-tier-wins) ──
        if is_active and overall_tier != "none":
            self._handle_escalation(strategy_name, overall_tier, overall_worst_metric, overall_worst_sigma)

        return rolling_eval

    def _evaluate_single_window(  # noqa: PLR0913 — keyword-only private helper, all params required
        self,
        *,
        strategy_name: str,
        trades: list[tuple[str, float, float]],
        starting_equity: float,
        baseline: dict[str, float] | None,
        config: _ResolvedDriftConfig,
        bars_per_year: float,
        slippage_scalar: float,
        slippage_stats: SlippageStats,
        evaluation_type: str,
        window_type: str,
        now_iso: str,
    ) -> DriftEvaluation | None:
        """Evaluate a single time window (rolling or inception).

        Returns a ``DriftEvaluation`` if the window has sufficient data,
        or ``None`` if fewer than ``_MIN_POINTS_FOR_METRIC`` trades exist.
        """
        # Build equity curve and compute metrics
        curve, pnls = self._build_equity_curve(trades, starting_equity)
        metrics = self._compute_metrics(curve, pnls, bars_per_year, config.tracked_metrics)
        metrics["slippage"] = slippage_scalar

        # Compute sigma deviations (skip if no baseline or insufficient data)
        sigma_deviations: dict[str, float | None] = {}
        if baseline is not None and len(trades) >= _MIN_POINTS_FOR_METRIC:
            for metric_name in config.escalation_metrics:
                baseline_val = baseline.get(metric_name)
                if baseline_val is None:
                    sigma_deviations[metric_name] = None
                    continue
                if metric_name == "slippage":
                    baseline_val = float(self._context.config.backtest.default_slippage_bps)
                rolling_std = self._compute_rolling_metric_variability(
                    trades,
                    starting_equity,
                    bars_per_year,
                    metric_name,
                )
                live_val = metrics.get(metric_name, _NAN)
                sigma_deviations[metric_name] = self._compute_sigma_deviation(
                    metric_name,
                    live_val,
                    baseline_val,
                    rolling_std,
                )
        elif len(trades) < _MIN_POINTS_FOR_METRIC:
            logger.info(
                "Insufficient %s data for '%s' (%d trades) — skipping sigma comparison",
                window_type,
                strategy_name,
                len(trades),
                extra=_STRATEGY_DOMAIN,
            )

        # Determine escalation tier for this window
        tier, worst_metric, worst_sigma, absolute_breaches = self._determine_escalation_tier(
            sigma_deviations,
            metrics,
            config,
        )

        # Build deviations list
        deviations = self._build_deviations_list(
            config.escalation_metrics,
            metrics,
            baseline or {},
            sigma_deviations,
            absolute_breaches,
        )

        return DriftEvaluation(
            strategy_name=strategy_name,
            evaluation_timestamp=now_iso,
            evaluation_type=evaluation_type,
            window_type=window_type,
            metrics=metrics,
            baseline=baseline or {},
            deviations=deviations,
            escalation_tier=tier,
            worst_metric=worst_metric,
            worst_sigma=worst_sigma,
            slippage=slippage_stats,
            regime_context=None,
        )

    def _get_starting_equity(self, strategy_name: str) -> float:
        """Get starting equity from CapitalAllocator, fallback to 100000."""
        try:
            summary = self._capital_allocator.get_capital_summary(strategy_name)
            return float(summary.allocated)
        except KeyError:
            logger.warning(
                "No capital allocation for '%s' — using fallback equity 100000",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )
            return 100_000.0

    def _get_bars_per_year(self, strategy_name: str) -> float:
        """Derive bars_per_year from baseline metadata or strategy timeframe."""
        # Check if metrics_json had a bar_size field
        raw = self._query_registry_metrics_json(strategy_name)
        bar_size: str | None = None
        has_bar_size = False
        if raw is not None:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and "bar_size" in parsed:
                    bar_size = str(parsed["bar_size"])
                    has_bar_size = True
            except (json.JSONDecodeError, TypeError):
                pass

        # Fallback timeframe — default "5 mins"
        return _compute_bars_per_year(bar_size, "5 mins", has_bar_size)

    def _get_slippage_scalar(self, strategy_name: str, config: _ResolvedDriftConfig) -> float:
        """Get the slippage scalar (mean or median) from observations."""
        observations = self._slippage_observations.get(strategy_name, [])
        if not observations:
            return _NAN
        bps_values = np.array([obs[1] for obs in observations], dtype=np.float64)
        if config.slippage_scalar == "median":
            return float(np.median(bps_values))
        return float(np.mean(bps_values))

    def _build_slippage_stats(self, strategy_name: str) -> SlippageStats:
        """Build SlippageStats from slippage observations."""
        observations = self._slippage_observations.get(strategy_name, [])
        count = len(observations)
        if count == 0:
            return SlippageStats(
                mean_bps=_NAN,
                median_bps=_NAN,
                p95_bps=_NAN,
                max_bps=_NAN,
                count=0,
            )
        bps_values = np.array([obs[1] for obs in observations], dtype=np.float64)
        return SlippageStats(
            mean_bps=float(np.mean(bps_values)),
            median_bps=float(np.median(bps_values)),
            p95_bps=float(np.percentile(bps_values, 95)),
            max_bps=float(np.max(bps_values)),
            count=count,
        )

    @staticmethod
    def _build_deviations_list(
        escalation_metrics: list[str],
        live_metrics: dict[str, float],
        baseline: dict[str, float],
        sigma_deviations: dict[str, float | None],
        absolute_breaches: dict[str, str | None],
    ) -> list[MetricDeviation]:
        """Build the list of MetricDeviation for the evaluation record.

        ``absolute_breaches`` maps metric name → tier name if an absolute
        threshold was breached, or ``None`` if not.
        """
        result: list[MetricDeviation] = [
            MetricDeviation(
                metric_name=metric_name,
                live_value=live_metrics.get(metric_name, _NAN),
                baseline_value=baseline.get(metric_name, _NAN),
                sigma_deviation=sigma_deviations.get(metric_name),
                absolute_breach=absolute_breaches.get(metric_name),
            )
            for metric_name in escalation_metrics
        ]
        return result

    def _persist_evaluation(self, evaluation: DriftEvaluation) -> None:
        """Persist a DriftEvaluation to the audit DB."""
        self._state_persistence.write_drift_evaluation(
            strategy_name=evaluation.strategy_name,
            evaluation_timestamp=evaluation.evaluation_timestamp,
            evaluation_type=evaluation.evaluation_type,
            window_type=evaluation.window_type,
            metrics_json=json.dumps(evaluation.metrics),
            baseline_json=json.dumps(evaluation.baseline),
            sigma_json=json.dumps({d.metric_name: d.sigma_deviation for d in evaluation.deviations}),
            escalation_tier=evaluation.escalation_tier,
            worst_metric=evaluation.worst_metric,
            worst_sigma=evaluation.worst_sigma,
            slippage_mean=evaluation.slippage.mean_bps if not math.isnan(evaluation.slippage.mean_bps) else None,
            slippage_median=evaluation.slippage.median_bps if not math.isnan(evaluation.slippage.median_bps) else None,
            slippage_p95=evaluation.slippage.p95_bps if not math.isnan(evaluation.slippage.p95_bps) else None,
            slippage_max=evaluation.slippage.max_bps if not math.isnan(evaluation.slippage.max_bps) else None,
            slippage_count=evaluation.slippage.count,
            regime_context=evaluation.regime_context,
        )

    def _handle_escalation(
        self,
        strategy_name: str,
        tier: str,
        worst_metric: str,
        worst_sigma: float,
    ) -> None:
        """Write risk event and trigger lifecycle transition for active strategies."""
        severity = _SEVERITY_MAP.get(tier, "WARNING")
        reason = f"drift_{tier}_{worst_metric}_{worst_sigma:.2f}"

        self._state_persistence.write_risk_event(
            strategy_name=strategy_name,
            symbol="*",
            event_type="drift_escalation",
            reason=reason,
            severity=severity,
        )

        from src.core.errors import StateTransitionError

        if tier == "pause":
            try:
                self._state_persistence.transition_state(
                    strategy_name,
                    "paused",
                    reason=reason,
                )
            except (KeyError, StateTransitionError) as exc:
                logger.info(
                    "Pause transition for '%s' already handled or failed: %s",
                    strategy_name,
                    exc,
                    extra=_STRATEGY_DOMAIN,
                )
        elif tier == "flatten":
            try:
                self._state_persistence.transition_state(
                    strategy_name,
                    "flattened",
                    reason=reason,
                )
            except (KeyError, StateTransitionError) as exc:
                logger.info(
                    "Flatten transition for '%s' already handled or failed: %s",
                    strategy_name,
                    exc,
                    extra=_STRATEGY_DOMAIN,
                )

    # ── Flatten execution (Layer 5, Task 9.2) ────────────────────────

    async def _execute_flatten(self, strategy_name: str, reason: str) -> None:
        """Cancel orders, flatten positions, transition state within 5s budget.

        Each step is wrapped in its own try/except so failure in any
        step does not prevent subsequent steps from executing.
        The entire sequence is wrapped in ``asyncio.wait_for(timeout=5.0)``
        as a safety net.
        """
        from src.core.errors import StateTransitionError

        async def _flatten_inner() -> None:
            # Step 1: Cancel all open orders for this strategy
            try:
                await self._dispatcher.cancel_strategy_orders(strategy_name)
            except Exception:
                logger.error(
                    "Flatten step 1 failed: cancel orders for '%s'",
                    strategy_name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

            # Step 2: Flatten all non-FLAT positions
            try:
                positions = self._execution_manager.ledger.get_positions_for_strategy(strategy_name)
                for symbol, position in positions.items():
                    if position.side != "FLAT":
                        try:
                            self._execution_manager.ledger.flatten_position(
                                strategy_name,
                                symbol,
                                close_reason="drift_flatten",
                            )
                        except KeyError:
                            logger.warning(
                                "Flatten step 2: position for '%s/%s' already closed",
                                strategy_name,
                                symbol,
                                extra=_STRATEGY_DOMAIN,
                            )
            except Exception:
                logger.error(
                    "Flatten step 2 failed: get/flatten positions for '%s'",
                    strategy_name,
                    exc_info=True,
                    extra=_STRATEGY_DOMAIN,
                )

            # Step 3: Transition state to "flattened"
            try:
                self._state_persistence.transition_state(
                    strategy_name,
                    "flattened",
                    reason=reason,
                )
            except StateTransitionError:
                logger.info(
                    "Flatten step 3: transition for '%s' already handled",
                    strategy_name,
                    extra=_STRATEGY_DOMAIN,
                )
            except KeyError:
                logger.error(
                    "Flatten step 3: strategy '%s' not registered",
                    strategy_name,
                    extra=_STRATEGY_DOMAIN,
                )

            # Step 4: Send notification (if notifier available)
            if self._notifier is not None:
                try:
                    await self._notifier.send_alert(
                        severity="CRITICAL",
                        message=f"Drift flatten triggered for strategy '{strategy_name}': {reason}",
                    )
                except Exception:
                    logger.error(
                        "Flatten step 4: notification failed for '%s'",
                        strategy_name,
                        exc_info=True,
                        extra=_STRATEGY_DOMAIN,
                    )

        try:
            await asyncio.wait_for(_flatten_inner(), timeout=5.0)
        except TimeoutError:
            logger.error(
                "Flatten sequence for '%s' exceeded 5s budget",
                strategy_name,
                extra=_STRATEGY_DOMAIN,
            )

    # ── Evaluation scheduling (Layer 5, Task 9.3) ────────────────────

    _HEAVY_TRADE_THRESHOLD: int = 500
    """Trade count above which evaluation is offloaded via asyncio.to_thread()."""

    async def run_eod_evaluation(self) -> list[DriftEvaluation]:
        """Mandatory end-of-session evaluation for all active strategies.

        Waits a 30-second grace period for pending fill callbacks, then
        evaluates all active strategies in alphabetical order.  Heavy
        computations (>500 trades) are offloaded via ``asyncio.to_thread()``.
        """
        await asyncio.sleep(30)

        all_states = self._state_persistence.get_all_states()
        active_names = sorted(name for name, state in all_states.items() if state == "active")

        results: list[DriftEvaluation] = []
        for name in active_names:
            evaluation = await self._run_single_evaluation(name)
            if evaluation is not None:
                results.append(evaluation)

        return results

    async def run_intraday_evaluation(self) -> list[DriftEvaluation]:
        """Periodic intraday evaluation.  Skips strategies with no new trades."""
        all_states = self._state_persistence.get_all_states()
        active_names = sorted(name for name, state in all_states.items() if state == "active")

        results: list[DriftEvaluation] = []
        for name in active_names:
            # Skip if no new trades since last evaluation
            last_eval_at = self._state_persistence.get_last_evaluation_at(name)
            if last_eval_at is not None:
                trades_since = self._state_persistence.get_strategy_trades(
                    name,
                    since=last_eval_at,
                )
                if len(trades_since) == 0:
                    logger.debug(
                        "Intraday skip for '%s': zero new trades since %s",
                        name,
                        last_eval_at,
                        extra=_STRATEGY_DOMAIN,
                    )
                    continue

            evaluation = await self._run_single_evaluation(name, "intraday")
            if evaluation is not None:
                results.append(evaluation)

        return results

    async def run_startup_catchup(self) -> list[DriftEvaluation]:
        """Catch-up evaluation on startup for strategies with evaluation gaps.

        For each active strategy, checks ``get_last_evaluation_at()``.
        If ``None`` or gap > 1 calendar day, runs a catch-up evaluation.
        """
        all_states = self._state_persistence.get_all_states()
        active_names = sorted(name for name, state in all_states.items() if state == "active")

        now = datetime.now(UTC)
        results: list[DriftEvaluation] = []

        for name in active_names:
            last_eval_at = self._state_persistence.get_last_evaluation_at(name)

            if last_eval_at is not None:
                try:
                    last_eval_dt = datetime.fromisoformat(last_eval_at)
                    gap = now - last_eval_dt
                    if gap <= timedelta(days=1):
                        logger.debug(
                            "Startup catchup skip for '%s': last eval %s (%.1f hours ago)",
                            name,
                            last_eval_at,
                            gap.total_seconds() / 3600,
                            extra=_STRATEGY_DOMAIN,
                        )
                        continue
                    gap_hours = gap.total_seconds() / 3600
                except (ValueError, TypeError):
                    gap_hours = -1.0  # Unknown gap — run catchup
            else:
                gap_hours = -1.0  # No prior evaluation — run full catchup

            # Count trades for logging
            trades = self._state_persistence.get_strategy_trades(name)
            logger.info(
                "Startup catchup for '%s': gap=%.1f hours, trades=%d",
                name,
                gap_hours,
                len(trades),
                extra=_STRATEGY_DOMAIN,
            )

            evaluation = await self._run_single_evaluation(name)
            if evaluation is not None:
                results.append(evaluation)

        return results

    async def _run_single_evaluation(
        self,
        strategy_name: str,
        evaluation_type: str = "eod",
    ) -> DriftEvaluation | None:
        """Run evaluate_strategy, offloading to thread if trade count is high."""
        # Check trade count for offloading decision
        trades = self._state_persistence.get_strategy_trades(strategy_name)
        if len(trades) > self._HEAVY_TRADE_THRESHOLD:
            return await asyncio.to_thread(self.evaluate_strategy, strategy_name, evaluation_type)
        return self.evaluate_strategy(strategy_name, evaluation_type)

    # ── Dashboard data API (Layer 6, Task 11.1) ──────────────────────

    def get_strategy_drift_state(self, strategy_name: str) -> DriftStrategyState | None:
        """Return current drift state for a single strategy.

        Returns ``None`` if the strategy has never been evaluated or
        is not registered.  Data is sourced from in-memory caches
        populated by ``evaluate_strategy()``.
        """
        latest = self._latest_evaluations.get(strategy_name)
        if latest is None:
            return None

        return DriftStrategyState(
            strategy_name=strategy_name,
            latest_evaluation=latest,
            current_tier=self._last_eval_tiers.get(strategy_name, "none"),
            baseline_metrics=self._baselines.get(strategy_name) or {},
            rolling_metrics=latest.metrics,
            inception_metrics=(
                self._latest_inception_evaluations[strategy_name].metrics
                if strategy_name in self._latest_inception_evaluations
                else {}
            ),
            slippage=latest.slippage,
            last_evaluation_at=self._state_persistence.get_last_evaluation_at(strategy_name),
        )

    def get_aggregate_drift_state(self) -> DriftAggregate:
        """Return aggregate drift status across all monitored strategies.

        ``tier_counts`` values sum to the total number of monitored
        strategies (those with at least one evaluation).
        """
        tier_counts: dict[str, int] = {"none": 0, "warn": 0, "pause": 0, "flatten": 0}
        warn_strategies: list[str] = []
        pause_strategies: list[str] = []
        flatten_strategies: list[str] = []

        for name, tier in self._last_eval_tiers.items():
            tier_counts[tier] = tier_counts.get(tier, 0) + 1
            if tier == "warn":
                warn_strategies.append(name)
            elif tier == "pause":
                pause_strategies.append(name)
            elif tier == "flatten":
                flatten_strategies.append(name)

        return DriftAggregate(
            tier_counts=tier_counts,
            warn_strategies=sorted(warn_strategies),
            pause_strategies=sorted(pause_strategies),
            flatten_strategies=sorted(flatten_strategies),
        )

    def get_drift_history(
        self,
        strategy_name: str,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        """Return historical drift evaluation records for a strategy.

        Delegates to ``StatePersistence.get_drift_evaluations()``.
        Validates ``limit`` in range 1-10000 and ``offset >= 0``.
        """
        clamped_limit = max(1, min(limit, 10_000))
        clamped_offset = max(0, offset)
        return self._state_persistence.get_drift_evaluations(
            strategy_name,
            limit=clamped_limit,
            offset=clamped_offset,
        )


# ── Public API ───────────────────────────────────────────────────────────

__all__: list[str] = [
    "DriftAggregate",
    "DriftEvaluation",
    "DriftMonitor",
    "DriftStrategyState",
    "MetricDeviation",
    "SlippageStats",
]
