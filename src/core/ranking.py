"""Pure scoring functions for entry priority ranking.

All functions are stateless, perform no I/O, and import only from
src/indicators/core, numpy, and Python stdlib.

Import boundary (enforced by import-linter):
  ALLOWED:  numpy, src.indicators.core, Python stdlib
  FORBIDDEN: src.execution, src.gateway, src.backtest, src.data,
             src.dashboard, src.notifications
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np

from src.core.const import RANKING_DEFAULT_LOOKBACK
from src.indicators.core import adx, atr, rsi


if TYPE_CHECKING:
    from numpy.typing import NDArray

__all__: list[str] = [
    "compute_composite_score",
    "momentum_score",
    "strength_score",
    "vol_adj_return_score",
]

_ZERO: np.float64 = np.float64(0.0)
"""Neutral score returned for all edge cases (short array, NaN, zero denominator)."""


def momentum_score(
    close: NDArray[np.float64],
    period: int,
) -> np.float64:
    """Rate-of-change momentum score at the last bar.

    Formula: ``(close[-1] - close[-1 - period]) / close[-1 - period]``

    Returns ``np.float64(0.0)`` when:

    - ``period < 1``.
    - Array has fewer than ``period + 1`` elements.
    - ``close[-1 - period] == 0.0`` (zero denominator).
    - Result is NaN.

    Parameters
    ----------
    close : NDArray[np.float64]
        1-D float64 close price array.
    period : int
        Lookback period (positive integer >= 1).

    Returns
    -------
    np.float64
        Momentum score scalar, or 0.0 on any edge case.
    """
    if period < 1 or len(close) < period + 1:
        return _ZERO
    denominator: float = float(close[-1 - period])
    if denominator == 0.0:
        return _ZERO
    result: float = (float(close[-1]) - denominator) / denominator
    if np.isnan(result):
        return _ZERO
    return np.float64(result)


def strength_score(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    rsi_period: int,
    adx_period: int | None = None,
) -> np.float64:
    """Combined RSI + ADX trend strength score at the last bar.

    Formula: ``(rsi_value / 100.0 + adx_value / 100.0) / 2.0``

    When *adx_period* is ``None``, both RSI and ADX use *rsi_period*
    (matching Req 2.3's "same period for both" default).

    Returns ``np.float64(0.0)`` when:

    - Any period < 1.
    - Array has fewer than ``max(rsi_period + 1, 2 * adx_period)`` elements
      (minimum for ADX to produce a non-NaN output).
    - Either indicator value at index -1 is NaN.
    - Indicator computation raises (e.g. period below indicator minimum).

    Parameters
    ----------
    high : NDArray[np.float64]
        1-D float64 high price array.
    low : NDArray[np.float64]
        1-D float64 low price array.
    close : NDArray[np.float64]
        1-D float64 close price array.
    rsi_period : int
        RSI lookback period (positive integer >= 1).
    adx_period : int | None
        ADX lookback period. Defaults to *rsi_period* when None.

    Returns
    -------
    np.float64
        Strength score scalar in [0.0, 1.0], or 0.0 on any edge case.
    """
    if adx_period is None:
        adx_period = rsi_period
    if rsi_period < 1 or adx_period < 1:
        return _ZERO
    min_len: int = max(rsi_period + 1, 2 * adx_period)
    if len(close) < min_len:
        return _ZERO
    try:
        rsi_values: NDArray[np.float64] = rsi(close, rsi_period)
        adx_values: NDArray[np.float64] = adx(high, low, close, adx_period)
    except (ValueError, TypeError):
        return _ZERO
    rsi_val: float = float(rsi_values[-1])
    adx_val: float = float(adx_values[-1])
    if np.isnan(rsi_val) or np.isnan(adx_val):
        return _ZERO
    result: float = (rsi_val / 100.0 + adx_val / 100.0) / 2.0
    if np.isnan(result):
        return _ZERO
    return np.float64(result)


def vol_adj_return_score(
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    close: NDArray[np.float64],
    atr_period: int,
    return_period: int | None = None,
) -> np.float64:
    """Volatility-adjusted return score at the last bar.

    Formula: ``(close[-1] - close[-1 - return_period]) / atr_value``

    When *return_period* is ``None``, it defaults to *atr_period*.

    Returns ``np.float64(0.0)`` when:

    - Any period < 1.
    - Array has fewer than ``max(atr_period, return_period) + 1`` elements.
    - ATR at index -1 is 0.0 (zero denominator) or NaN.
    - Result is NaN.
    - ATR computation raises (e.g. mismatched array lengths).

    Parameters
    ----------
    high : NDArray[np.float64]
        1-D float64 high price array.
    low : NDArray[np.float64]
        1-D float64 low price array.
    close : NDArray[np.float64]
        1-D float64 close price array.
    atr_period : int
        ATR lookback period (positive integer >= 1).
    return_period : int | None
        Return calculation period. Defaults to *atr_period* when None.

    Returns
    -------
    np.float64
        Volatility-adjusted return score scalar, or 0.0 on any edge case.
    """
    if return_period is None:
        return_period = atr_period
    if atr_period < 1 or return_period < 1:
        return _ZERO
    min_len: int = max(atr_period, return_period) + 1
    if len(close) < min_len:
        return _ZERO
    try:
        atr_values: NDArray[np.float64] = atr(high, low, close, atr_period)
    except (ValueError, TypeError):
        return _ZERO
    atr_val: float = float(atr_values[-1])
    if atr_val == 0.0 or np.isnan(atr_val):
        return _ZERO
    numerator: float = float(close[-1]) - float(close[-1 - return_period])
    result: float = numerator / atr_val
    if np.isnan(result):
        return _ZERO
    return np.float64(result)


def compute_composite_score(
    close: NDArray[np.float64],
    high: NDArray[np.float64],
    low: NDArray[np.float64],
    weights: dict[str, float],
    lookback_periods: dict[str, int],
) -> float:
    """Compute weighted composite score from the three scoring components.

    Formula::

      score = (momentum_weight * momentum_score)
            + (strength_weight * strength_score)
            + (vol_adj_weight * vol_adj_return_score)

    Weight keys: ``"momentum"``, ``"strength"``, ``"vol_adj_return"``.
    Missing weight keys default to 0.0.

    Lookback keys: ``"momentum_period"``, ``"strength_rsi_period"``,
    ``"strength_adx_period"``, ``"vol_adj_atr_period"``,
    ``"vol_adj_return_period"``. Missing lookback keys default to 14.

    Returns plain ``float`` (not ``np.float64``) for JSON serialization
    compatibility. Returns 0.0 when all weights are 0.0 or all component
    scores are 0.0.

    Parameters
    ----------
    close : NDArray[np.float64]
        1-D float64 close price array.
    high : NDArray[np.float64]
        1-D float64 high price array.
    low : NDArray[np.float64]
        1-D float64 low price array.
    weights : dict[str, float]
        Component blend weights. Unrecognized keys are ignored.
    lookback_periods : dict[str, int]
        Per-component lookback periods. Missing keys default to 14.

    Returns
    -------
    float
        Weighted composite score (plain Python float).
    """
    w_mom: float = float(weights.get("momentum", 0.0))
    w_str: float = float(weights.get("strength", 0.0))
    w_vol: float = float(weights.get("vol_adj_return", 0.0))

    mom_period: int = int(lookback_periods.get("momentum_period", RANKING_DEFAULT_LOOKBACK))
    str_rsi_period: int = int(lookback_periods.get("strength_rsi_period", RANKING_DEFAULT_LOOKBACK))
    str_adx_period: int = int(lookback_periods.get("strength_adx_period", RANKING_DEFAULT_LOOKBACK))
    vol_atr_period: int = int(lookback_periods.get("vol_adj_atr_period", RANKING_DEFAULT_LOOKBACK))
    vol_ret_period: int = int(lookback_periods.get("vol_adj_return_period", RANKING_DEFAULT_LOOKBACK))

    score: float = 0.0
    if w_mom != 0.0:
        score += w_mom * float(momentum_score(close, mom_period))
    if w_str != 0.0:
        score += w_str * float(strength_score(high, low, close, str_rsi_period, str_adx_period))
    if w_vol != 0.0:
        score += w_vol * float(vol_adj_return_score(high, low, close, vol_atr_period, vol_ret_period))

    if np.isnan(score):
        return 0.0
    return float(score)
