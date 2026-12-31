"""How far a release is with the paper step (R72, R93). It only counts, and promotes nothing.

The number of trades that paper needs follows from the backtest behind the
release: what it makes on average in a few months. For a list of symbols,
rebalances with orders count instead of trades.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from datetime import date


__all__: list[str] = ["PaperProgress", "PaperRules", "progress", "trades_needed"]

_DAYS_A_MONTH = 365.25 / 12
_WEEKDAYS = 5


@dataclass(frozen=True)
class PaperRules:
    """The settings ``promotion.paper_*``."""

    trading_days: int
    months: int
    months_slow: int
    """For a strategy that decides weekly or less often."""
    least_trades: int
    most_trades: int


@dataclass(frozen=True)
class PaperProgress:
    days: int
    days_needed: int
    trades: int
    """Complete ones that match the backtest, or rebalances."""
    trades_needed: int
    open_differences: int
    likely: date | None
    """When both numbers will probably be reached. ``None`` if the backtest makes no trades."""

    @property
    def complete(self) -> bool:
        """Whether both numbers are reached and no difference is open."""
        return self.days >= self.days_needed and self.trades >= self.trades_needed and not self.open_differences


def _months(first_day: date, last_day: date) -> float:
    return ((last_day - first_day).days + 1) / _DAYS_A_MONTH


def trades_needed(trades: int, first_day: date, last_day: date, *, slow: bool, rules: PaperRules) -> int:
    """The trades of a backtest from *first_day* to *last_day* in the period, within the bounds."""
    period = rules.months_slow if slow else rules.months
    average = trades / _months(first_day, last_day) * period
    return min(max(math.floor(average + 0.5), rules.least_trades), rules.most_trades)


def progress(  # noqa: PLR0913 - one argument for each number
    rules: PaperRules,
    *,
    needed: int,
    backtest_trades: int,
    first_day: date,
    last_day: date,
    days: int,
    trades: int,
    open_differences: int,
    today: date,
) -> PaperProgress:
    """*first_day* and *last_day* are those of the backtest, *days* and *trades* those on paper so far."""
    by_days = _after_weekdays(today, max(rules.trading_days - days, 0))
    likely: date | None = by_days
    if missing := max(needed - trades, 0):
        a_month = backtest_trades / _months(first_day, last_day)
        likely = max(by_days, today + timedelta(days=math.ceil(missing / a_month * _DAYS_A_MONTH))) if a_month else None
    return PaperProgress(days, rules.trading_days, trades, needed, open_differences, likely)


def _after_weekdays(day: date, count: int) -> date:
    """*count* weekdays after *day*. Holidays are not known here, so the date is a likely one."""
    while count:
        day += timedelta(days=1)
        count -= day.weekday() < _WEEKDAYS
    return day
