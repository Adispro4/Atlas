"""What a strategy with these daily returns is likely to do in a year (R51, R73, R96).

Years are drawn from its own days at random, in blocks, because good and bad
days come in groups. Research shows the result before promotion, and the drift
check of ``live.py`` takes its limits from the same calculation.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import TYPE_CHECKING, Any

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from numpy.typing import NDArray


__all__: list[str] = [
    "BLOCK_DAYS",
    "LEAST_DAYS",
    "LikelyFigures",
    "LikelyRange",
    "LikelyYear",
    "likely_figures",
    "likely_range",
    "likely_year",
    "probability_above_zero",
]

BLOCK_DAYS = 20
"""About a month, which keeps a usual trade of a daily strategy in one piece."""
LEAST_DAYS = 60
"""With fewer days, the drawn years would repeat a handful of blocks."""
_LEAST_DAYS_OF_SCORE = 20
_SESSIONS = 252
_DRAWS = 10_000
_DRAWS_AT_ONCE = 1_000
_SEED = 20_260_101
_NO_SPREAD = 1e-12


@dataclass(frozen=True)
class LikelyYear:
    """What the drawn years look like. Shares are 0 to 1, and a fall of 0.1 is one of 10%."""

    returns: NDArray[np.float64]
    """The return of each drawn year, from the worst to the best."""
    falls: NDArray[np.float64]
    """The largest fall from a highest point in each drawn year, from the smallest to the largest."""

    def chance_of_fall(self, fall: float) -> float:
        """The share of years with a fall of at least *fall*."""
        return float(np.mean(self.falls >= fall))

    def fall_reached_by(self, share: float) -> float:
        """The fall that only this *share* of the years reaches."""
        return float(np.quantile(self.falls, 1 - share))

    def return_at(self, share: float) -> float:
        """The return that this *share* of the years stays below."""
        return float(np.quantile(self.returns, share))

    @property
    def chance_of_loss(self) -> float:
        """The share of years that end lower than they began."""
        return float(np.mean(self.returns < 0))


def likely_year(daily_returns: Sequence[float]) -> LikelyYear | None:
    """Draw 10,000 years of 252 sessions from *daily_returns*, given in the order of the days.

    Each year is put together from blocks of 20 days in a row that begin on any
    day. After the last day a block goes on with the first, so every day is
    equally likely. The same returns always give the same answer. ``None`` if
    there are fewer than 60 days. Raises ``ValueError`` for a return that is not
    a number or loses more than everything.
    """
    days = _days_of(daily_returns)
    if days is None:
        return None
    returns, falls = [], []
    for drawn in _drawn(days, _SESSIONS):
        curves = np.cumprod(1 + drawn, axis=1)
        returns.append(curves[:, -1] - 1)
        falls.append(_largest_falls(curves))
    return LikelyYear(returns=np.sort(np.concatenate(returns)), falls=np.sort(np.concatenate(falls)))


@dataclass(frozen=True)
class LikelyRange:
    """Where the drawn curves are after each session. Each value is a return since the start."""

    low: NDArray[np.float64]
    """5 of 100 curves are below it."""
    middle: NDArray[np.float64]
    """Half of the curves are below it."""
    high: NDArray[np.float64]
    """95 of 100 curves are below it."""


def likely_range(daily_returns: Sequence[float], sessions: int) -> LikelyRange | None:
    """The range of the curves of *sessions* sessions that are drawn from *daily_returns* (R51).

    The draws are those of ``likely_year()``, so the value for session 252 is the
    one of ``return_at()``. ``None`` with fewer than 60 days. Raises
    ``ValueError`` as ``likely_year()`` does, and if *sessions* is below 1.
    """
    days = _days_of(daily_returns)
    if sessions < 1:
        msg = f"a range needs at least one session, not {sessions}"
        raise ValueError(msg)
    if days is None:
        return None
    curves = np.empty((_DRAWS, sessions), dtype=np.float64)
    for part, drawn in enumerate(_drawn(days, sessions)):
        curves[part * _DRAWS_AT_ONCE : (part + 1) * _DRAWS_AT_ONCE] = np.cumprod(1 + drawn, axis=1) - 1
    low, middle, high = np.quantile(curves, (0.05, 0.5, 0.95), axis=0, overwrite_input=True)
    return LikelyRange(low=low, middle=middle, high=high)


@dataclass(frozen=True)
class LikelyFigures:
    """The range from 5 of 100 to 95 of 100 drawn periods, as (lowest, highest)."""

    yearly_return: tuple[float, float]
    """The return of the period, compounded to 252 sessions."""
    sharpe: tuple[float, float] | None
    """``None`` if the returns do not vary."""
    largest_fall: tuple[float, float]
    """From a highest point, the start included. 0.1 is a fall of 10%."""


def likely_figures(daily_returns: Sequence[float], sessions: int) -> LikelyFigures | None:
    """What periods of *sessions* sessions drawn from *daily_returns* show.

    The draws are those of ``likely_range()``. ``None`` with fewer than 60 days.
    Raises ``ValueError`` as ``likely_year()`` does, and if *sessions* is below 2.
    """
    days = _days_of(daily_returns)
    if sessions < 2:  # noqa: PLR2004 - one return has no spread
        msg = f"figures need at least two sessions, not {sessions}"
        raise ValueError(msg)
    if days is None:
        return None
    yearly, sharpes, falls = [], [], []
    for drawn in _drawn(days, sessions):
        curves = np.cumprod(1 + drawn, axis=1)
        with np.errstate(over="ignore"):
            yearly.append(curves[:, -1] ** (_SESSIONS / sessions) - 1)
        spread = drawn.std(axis=1, ddof=1)
        varies = spread > _NO_SPREAD
        sharpes.append(drawn.mean(axis=1)[varies] / spread[varies] * math.sqrt(_SESSIONS))
        falls.append(_largest_falls(curves))
    found = np.concatenate(sharpes)
    return LikelyFigures(
        yearly_return=_between(np.concatenate(yearly)),
        sharpe=_between(found) if found.size else None,
        largest_fall=_between(np.concatenate(falls)),
    )


def _days_of(daily_returns: Sequence[float]) -> NDArray[np.float64] | None:
    days = np.asarray(daily_returns, dtype=np.float64)
    if not np.all(np.isfinite(days)) or np.any(days < -1):
        msg = "a daily return must be a number of at least -1"
        raise ValueError(msg)
    return None if days.size < LEAST_DAYS else days


def _drawn(days: NDArray[np.float64], sessions: int) -> Iterator[NDArray[np.float64]]:
    """The daily returns of the drawn periods, in parts of 1,000 periods, one in each row.

    Each period is cut from a draw of at least a year, so that shorter periods
    are the beginnings of the drawn years.
    """
    random = np.random.default_rng(_SEED)
    blocks = -(-max(sessions, _SESSIONS) // BLOCK_DAYS)
    for _ in range(_DRAWS // _DRAWS_AT_ONCE):
        first = random.integers(0, days.size, size=(_DRAWS_AT_ONCE, blocks, 1))
        places = (first + np.arange(BLOCK_DAYS)) % days.size
        yield days[places.reshape(_DRAWS_AT_ONCE, -1)[:, :sessions]]


def _largest_falls(curves: NDArray[np.floating[Any]]) -> NDArray[np.floating[Any]]:
    highest = np.maximum(np.maximum.accumulate(curves, axis=1), 1.0)
    falls: NDArray[np.floating[Any]] = np.max(1 - curves / highest, axis=1)
    return falls


def _between(values: NDArray[np.float64]) -> tuple[float, float]:
    low, high = np.quantile(values, (0.05, 0.95))
    return float(low), float(high)


def probability_above_zero(returns: NDArray[np.float64]) -> float | None:
    """The probabilistic Sharpe ratio against 0: how sure it is that these daily returns come from a real gain.

    By Bailey and López de Prado (2012): skew to the left and large single days
    lower it. ``None`` with fewer than 20 days, or if they do not vary.
    """
    if len(returns) < _LEAST_DAYS_OF_SCORE or not np.isfinite(returns).all():
        return None
    deviations = returns - returns.mean()
    spread = math.sqrt(float((deviations**2).mean()))
    if spread < 1e-12:  # noqa: PLR2004 - it never traded, or every day was alike
        return None
    skew = float((deviations**3).mean()) / spread**3
    kurtosis = float((deviations**4).mean()) / spread**4
    sharpe = float(returns.mean()) / float(returns.std(ddof=1))
    variance = 1 - skew * sharpe + (kurtosis - 1) / 4 * sharpe**2
    if variance <= 0:
        return None
    return NormalDist().cdf(sharpe * math.sqrt(len(returns) - 1) / math.sqrt(variance))
