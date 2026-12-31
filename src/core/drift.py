"""How far a strategy in trading is from what its backtest makes likely (R73, R94).

Only arithmetic: ``live.py`` measures and acts with it, and research and the
dashboard show the same figures. A fall of 0.1 is one of 10%.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from enum import IntEnum
from typing import TYPE_CHECKING, Literal

import numpy as np

from src.core.resampling import likely_year, probability_above_zero


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


__all__: list[str] = [
    "DRIFT_PAUSE",
    "HALF",
    "TRADE_SESSIONS",
    "DriftAnswer",
    "Expected",
    "Fall",
    "Level",
    "Limits",
    "Standing",
    "Step",
    "advance",
    "expected_closings",
    "fall_now",
    "limits_of",
    "score_with",
    "slippage_sign",
    "trades_sign",
]

type DriftAnswer = Literal["keep", "pause", "change"]
"""What the operator decides after a prompt."""

DRIFT_PAUSE = "drift check: "
"""How the reason of a pause by the drift check begins. Resuming after it measures anew."""

TRADE_SESSIONS = 63
"""About three months."""
HALF = 0.5
_YEAR = timedelta(days=365)
_LEAST_ORDERS = 20
_CHANCE = 1.645
"""Standard errors above which only 5 of 100 averages lie by chance."""
_LEAST_SPREAD = 1e-9


class Level(IntEnum):
    """What the operator should do."""

    AS_EXPECTED = 0
    LOOK = 1
    LOOK_SOON = 2


@dataclass(frozen=True)
class Expected:
    """What a release brings from research. Stored with it as JSON."""

    returns: Sequence[float]
    """Daily returns of the days that were not used to develop it, in their order."""
    closings: tuple[int, int] | None
    """The fewest and most closings in any 63 sessions of its backtest."""
    slippage_bps: float
    """What the backtest assumed for each fill at the open or by a stop."""

    def to_json(self) -> str:
        """The text that ``from_json()`` reads."""
        return json.dumps(
            {"returns": list(self.returns), "closings": self.closings, "slippage_bps": self.slippage_bps},
            allow_nan=False,
        )

    @classmethod
    def from_json(cls, text: str) -> Expected:
        """Raises ``ValueError``, ``KeyError`` or ``TypeError`` if *text* is something else."""
        raw = json.loads(text)
        closings = raw["closings"]
        return cls(
            returns=[float(value) for value in raw["returns"]],
            closings=None if closings is None else (int(closings[0]), int(closings[1])),
            slippage_bps=float(raw["slippage_bps"]),
        )


@dataclass(frozen=True)
class Limits:
    """The falls from which on a strategy needs a look."""

    look: float
    act: float

    def level(self, fall: float) -> Level:
        """The level of a *fall* alone, without the other signs."""
        if fall <= 0:
            return Level.AS_EXPECTED
        return Level.LOOK_SOON if fall >= self.act else Level.LOOK if fall >= self.look else Level.AS_EXPECTED


def limits_of(returns: Sequence[float], look_share: float, act_share: float) -> Limits | None:
    """The falls that only these shares of working strategies reach in a year. ``None`` with fewer than 60 days."""
    year = likely_year(returns)
    return None if year is None else Limits(year.fall_reached_by(look_share), year.fall_reached_by(act_share))


# ── The fall ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fall:
    """Where the results stand below their highest point."""

    now: float
    since: date
    """The day of the highest point."""


def fall_now(start: date, returns: Sequence[tuple[date, float]]) -> Fall:
    """The distance of the last day to the highest point of the 365 days up to it.

    *start* is the day from whose close on the *returns* are measured. It
    counts as a point itself while it is in that time.
    """
    points = [(start, 1.0)]
    for day, value in returns:
        points.append((day, points[-1][1] * (1 + max(value, -1.0))))
    last_day, last = points[-1]
    highest_day, highest = max(
        ((day, value) for day, value in points if day > last_day - _YEAR), key=lambda point: point[1]
    )
    return Fall(1 - last / highest if highest > 0 else 1.0, highest_day)


@dataclass(frozen=True)
class Standing:
    """What is remembered from one check to the next."""

    told: Level = Level.AS_EXPECTED
    """The highest level that the operator was told since the strategy was last as expected."""
    deepest: float = 0.0
    """The largest fall since then."""
    halved: bool = False


@dataclass(frozen=True)
class Step:
    """What follows from one check."""

    standing: Standing
    level: Level
    prompt: bool
    """Whether to ask the operator now."""
    pause: bool


def advance(
    before: Standing, fall: float, limits: Limits, *, signs: bool, automatic: bool, pause_at: float | None = None
) -> Step:
    """Go on from the last check.

    A level is told once. It counts again after the strategy has been as
    expected and has made up half of its deepest fall, and half size ends at
    that point too. *pause_at* is an earlier fall at which an *automatic*
    strategy pauses.
    """
    of_fall = limits.level(fall)
    level = max(of_fall, Level.LOOK) if signs else of_fall
    pause = automatic and fall > 0 and fall >= min(limits.act, pause_at if pause_at is not None else limits.act)
    if pause:
        level = Level.LOOK_SOON
    deepest = max(before.deepest, fall)
    # A strategy that was only told of for another sign has no fall to make up.
    made_up = of_fall is Level.AS_EXPECTED and not pause and (deepest < limits.look or fall <= deepest * HALF)
    halved = automatic and not made_up and (before.halved or of_fall >= Level.LOOK)
    if made_up and level is Level.AS_EXPECTED:
        standing = Standing()
    else:
        standing = Standing(max(before.told, level), fall if made_up else deepest, halved)
    return Step(standing, level, prompt=level > before.told, pause=pause)


# ── Other signs ──────────────────────────────────────────────────────────────


def expected_closings(days: Sequence[date], closings: Mapping[date, int]) -> tuple[int, int] | None:
    """The fewest and most closings in any 63 of the *days* in a row, or ``None`` with less than two such periods."""
    if len(days) < 2 * TRADE_SESSIONS:
        return None
    total = np.cumsum([0, *(closings.get(day, 0) for day in days)])
    windows = total[TRADE_SESSIONS:] - total[:-TRADE_SESSIONS]
    return int(windows.min()), int(windows.max())


def trades_sign(closings: int, expected: tuple[int, int] | None) -> str | None:
    """Whether the closings of the last 63 sessions are too few or too many, in words."""
    if expected is None or expected[0] <= closings <= expected[1]:
        return None
    times = "once" if closings == 1 else f"{closings} times"
    fewest, most = expected
    backtest = f"{fewest}" if fewest == most else f"between {fewest} and {most}"
    return f"it closed positions {times if closings else 'not once'} in {TRADE_SESSIONS} sessions, its backtest {backtest} times"


def slippage_sign(costs: Sequence[tuple[float, float]]) -> str | None:
    """Whether fills cost more than assumed, by more than chance explains.

    *costs* are the real and the assumed cost of each order in hundredths of a percent.
    """
    if len(costs) < _LEAST_ORDERS:
        return None
    real = np.array([cost for cost, _ in costs], dtype=np.float64)
    beyond = real - np.array([assumed for _, assumed in costs], dtype=np.float64)
    average, spread = float(beyond.mean()), float(beyond.std(ddof=1))
    if average <= _LEAST_SPREAD or average <= _CHANCE * spread / math.sqrt(len(costs)):
        return None
    assumed = float(real.mean()) - average
    return (
        f"its last {len(costs)} orders cost {real.mean() / 100:.2f}% of slippage on average, "
        f"and the backtest assumes {assumed / 100:.2f}%"
    )


def score_with(unseen: Sequence[float], traded: Sequence[float]) -> float | None:
    """The confidence score (R77) of the unseen days of research and the days in trading together."""
    return probability_above_zero(np.asarray([*unseen, *traded], dtype=np.float64))
