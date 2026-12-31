"""What a strategy with these daily returns is likely to do in a year (R51, R73, R96).

Years are drawn from its own days at random, in blocks, because good and bad
days come in groups. Research shows the result before promotion, and the drift
check of ``live.py`` takes its limits from the same calculation.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Sequence

    from numpy.typing import NDArray


__all__: list[str] = ["BLOCK_DAYS", "LEAST_DAYS", "LikelyYear", "likely_year"]

BLOCK_DAYS = 20
"""About a month, which keeps a usual trade of a daily strategy in one piece."""
LEAST_DAYS = 60
"""With fewer days, the drawn years would repeat a handful of blocks."""
_SESSIONS = 252
_DRAWS = 10_000
_DRAWS_AT_ONCE = 1_000
_SEED = 20_260_101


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
    days = np.asarray(daily_returns, dtype=np.float64)
    if not np.all(np.isfinite(days)) or np.any(days < -1):
        msg = "a daily return must be a number of at least -1"
        raise ValueError(msg)
    if days.size < LEAST_DAYS:
        return None
    random = np.random.default_rng(_SEED)
    blocks = -(-_SESSIONS // BLOCK_DAYS)
    returns, falls = [], []
    for _ in range(_DRAWS // _DRAWS_AT_ONCE):
        first = random.integers(0, days.size, size=(_DRAWS_AT_ONCE, blocks, 1))
        places = (first + np.arange(BLOCK_DAYS)) % days.size
        drawn = days[places.reshape(_DRAWS_AT_ONCE, -1)[:, :_SESSIONS]]
        curves = np.cumprod(1 + drawn, axis=1)
        highest = np.maximum(np.maximum.accumulate(curves, axis=1), 1.0)
        falls.append(np.max(1 - curves / highest, axis=1))
        returns.append(curves[:, -1] - 1)
    return LikelyYear(returns=np.sort(np.concatenate(returns)), falls=np.sort(np.concatenate(falls)))
