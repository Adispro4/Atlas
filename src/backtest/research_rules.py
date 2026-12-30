"""The rules by which research judges a strategy: what a search may choose, and how sure a result is.

Only calculations, without files or databases. Every step and every page takes
them from here, so that they judge alike. Sections 6 and 7 of
``docs/specs/dashboard/spec.md`` say why (R70, R76, R77, R96).
"""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from statistics import NormalDist
from typing import TYPE_CHECKING

import numpy as np


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence
    from datetime import date

    from numpy.typing import NDArray


__all__: list[str] = [
    "Choice",
    "Confidence",
    "Outcome",
    "Window",
    "choose",
    "confidence",
    "judge",
    "mark_of",
    "walk_forward_windows",
]

MIN_WINDOW_DAYS = 20
"""A test window of fewer sessions says nothing."""

type Setting = tuple[int, ...]
"""Which value of each range, counted from 0."""


# ── Periods ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Window:
    """One round of walk-forward. All days are included."""

    tune_from: date
    tune_to: date
    test_from: date
    test_to: date


def walk_forward_windows(
    sessions: Sequence[date], count: int, tuning_ratio: int, *, fixed_start: bool = False
) -> list[Window]:
    """*count* test windows of equal length that follow each other up to the last session.

    Each comes after a tuning window *tuning_ratio* times as long, which moves
    along, or grows from the first session if *fixed_start*. Sessions that are
    left over belong to the first tuning window.
    """
    length = len(sessions) // (tuning_ratio + count)
    if length < MIN_WINDOW_DAYS:
        msg = (
            f"{len(sessions)} sessions are too few for {count} test windows of at least {MIN_WINDOW_DAYS} sessions, "
            f"each after a tuning period {tuning_ratio} times as long"
        )
        raise ValueError(msg)
    windows = []
    for number in range(count):
        test = len(sessions) - (count - number) * length
        first = 0 if fixed_start or number == 0 else test - tuning_ratio * length
        windows.append(Window(sessions[first], sessions[test - 1], sessions[test], sessions[test + length - 1]))
    return windows


# ── The choice of a search ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Outcome:
    """What one setting of a search reached, after costs."""

    sharpe: float
    """0 if it never traded."""
    total_return: float


@dataclass(frozen=True)
class Choice:
    """A setting and what its neighbours say about it."""

    setting: Setting
    outcome: Outcome
    neighbourhood: float
    """Average Sharpe of the setting and its neighbours."""
    neighbours: float | None
    """Average Sharpe of the neighbours alone, one step away in one range. ``None`` without any."""
    flags: tuple[str, ...]
    """Why it looks like luck. Empty if it does not."""
    at_edge: tuple[int, ...]
    """The ranges in which it is the first or last value, so that a wider one could be better."""


def choose(sizes: Sequence[int], outcomes: Mapping[Setting, Outcome], least_share: float) -> Choice:
    """The setting whose neighbourhood is best on average, and whether that looks like luck (R76).

    *sizes* are the numbers of values of the ranges. A setting that is missing
    from *outcomes* was not possible. Raises ``ValueError`` if none was.
    """
    if not outcomes:
        msg = "none of the settings is possible"
        raise ValueError(msg)
    # On a tie the better one wins, then the one with the lower values, so that the choice is always the same.
    best = max(
        outcomes,
        key=lambda setting: (
            _average([outcomes[setting], *_neighbours(sizes, outcomes, setting)]),
            outcomes[setting].sharpe,
            tuple(-place for place in setting),
        ),
    )
    return judge(sizes, outcomes, best, least_share)


def judge(sizes: Sequence[int], outcomes: Mapping[Setting, Outcome], setting: Setting, least_share: float) -> Choice:
    """What the neighbours say about *setting*. Raises ``KeyError`` if it was not tried."""
    own = outcomes[setting]
    around = _neighbours(sizes, outcomes, setting)
    top = max(outcome.sharpe for outcome in outcomes.values())
    average = _average(around) if around else None
    flags = []
    if top <= 0:
        flags.append("no setting has a Sharpe ratio above 0")
    if own.total_return < 0:
        flags.append("it loses money itself")
    if top > 0 and own.sharpe < least_share * top:
        # Otherwise the neighbour of one lucky setting, which has only that one beside it, would pass.
        flags.append(
            f"its own Sharpe ratio of {own.sharpe:.2f} is less than {least_share:.0%} of the best result of {top:.2f}"
        )
    if average is None:
        flags.append("no neighbour could be tested")
    elif top > 0 and average < least_share * top:
        flags.append(
            f"its neighbours reach a Sharpe ratio of {average:.2f} on average, less than {least_share:.0%} of the "
            f"best result of {top:.2f}"
        )
    if losing := sum(outcome.total_return < 0 for outcome in around):
        flags.append(f"{losing} of its {len(around)} neighbours lose{'s' if losing == 1 else ''} money")
    return Choice(
        setting=setting,
        outcome=own,
        neighbourhood=_average([own, *around]),
        neighbours=average,
        flags=tuple(flags),
        at_edge=tuple(number for number, place in enumerate(setting) if place in {0, sizes[number] - 1}),
    )


def _neighbours(sizes: Sequence[int], outcomes: Mapping[Setting, Outcome], setting: Setting) -> list[Outcome]:
    """The outcomes one step away in one range."""
    found = []
    for number, step in itertools.product(range(len(sizes)), (-1, 1)):
        other = (*setting[:number], setting[number] + step, *setting[number + 1 :])
        if other in outcomes:
            found.append(outcomes[other])
    return found


def _average(outcomes: Sequence[Outcome]) -> float:
    return sum(outcome.sharpe for outcome in outcomes) / len(outcomes)


# ── The confidence score ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class Confidence:
    """How sure it is that a strategy makes money after costs (R77)."""

    score: float | None
    """Probability that the true Sharpe ratio is above 0. ``None`` if the returns do not tell."""
    mark: float
    """What the score must reach. It rises with the versions that were tested."""
    enough_trades: bool

    @property
    def passed(self) -> bool:
        return self.score is not None and self.enough_trades and self.score >= self.mark


def mark_of(versions: int, least_score: float) -> float:
    """What the score must reach after so many tested *versions*, if one alone needs *least_score*."""
    return 1 - (1 - least_score) / max(versions, 1)


def confidence(
    returns: Sequence[float], trades: int, versions: int, *, least_score: float, least_trades: int
) -> Confidence:
    """The probabilistic Sharpe ratio of the daily *returns* of unseen days, against 0.

    *trades* were closed on those days. *versions* of the strategy were tested
    on the period, and each one raises the mark, because the best of many
    looks better than it is.
    """
    mark = mark_of(versions, least_score)
    return Confidence(_probability_above_zero(np.asarray(returns, dtype=np.float64)), mark, trades >= least_trades)


def _probability_above_zero(returns: NDArray[np.float64]) -> float | None:
    """By Bailey and López de Prado (2012): skew to the left and large single days lower it."""
    if len(returns) < MIN_WINDOW_DAYS or not np.isfinite(returns).all():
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
