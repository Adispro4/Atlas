"""How alike the daily returns of two strategies are (R96).

Research compares the unseen days of backtests with it, and the Drift page of the
dashboard shows the same figures.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date


__all__: list[str] = ["LEAST_SHARED", "Comparison", "compare_returns"]

LEAST_SHARED = 20
"""Days or weeks that two strategies must share to be compared (R96)."""


@dataclass(frozen=True)
class Comparison:
    """How alike the daily returns of two strategies are."""

    state: str
    """``measured``, ``not_enough_days`` or ``no_variation``."""
    unit: str
    """``days`` or ``weeks``."""
    count: int
    """Shared ones."""
    correlation: float | None


def compare_returns(one: Mapping[date, float], other: Mapping[date, float], *, same_markets: bool) -> Comparison:
    """Correlate the days that both have, or for other markets the weeks (R96).

    A week is compounded from the days of each strategy within the span of days
    that both cover.
    """
    unit = "days" if same_markets else "weeks"
    first: Mapping[Any, float] = one
    second: Mapping[Any, float] = other
    if not same_markets and one and other:
        begin_on, end_on = max(min(one), min(other)), min(max(one), max(other))
        first, second = _weeks(one, begin_on, end_on), _weeks(other, begin_on, end_on)
    shared = sorted(first.keys() & second.keys())
    if len(shared) < LEAST_SHARED:
        return Comparison("not_enough_days", unit, len(shared), None)
    mine = np.array([first[key] for key in shared], dtype=np.float64)
    theirs = np.array([second[key] for key in shared], dtype=np.float64)
    if np.ptp(mine) == 0 or np.ptp(theirs) == 0:
        return Comparison("no_variation", unit, len(shared), None)
    return Comparison("measured", unit, len(shared), float(np.clip(np.corrcoef(mine, theirs)[0, 1], -1, 1)))


def _weeks(returns: Mapping[date, float], begin_on: date, end_on: date) -> dict[tuple[int, int], float]:
    """The return of each ISO week, from the days from *begin_on* to *end_on*."""
    weeks: dict[tuple[int, int], float] = {}
    for day, value in returns.items():
        if begin_on <= day <= end_on:
            week = day.isocalendar()[:2]
            weeks[week] = (1 + weeks.get(week, 0.0)) * (1 + value) - 1
    return weeks
