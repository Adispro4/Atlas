"""The arithmetic that decides an order's price and size, shared by live trading and the strategy backtest.

``src/execution`` and ``src/backtest`` may not import each other, so a rule
that both must follow lives here. Every function is pure: no I/O, no clock, no
logging. Money is ``Decimal``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP, Decimal
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable
    from datetime import date


__all__: list[str] = [
    "US_STEPS",
    "PriceSteps",
    "StopEntryRule",
    "affordable_shares",
    "brackets_fit",
    "brackets_fit_entry",
    "concentration_problem",
    "currency_exposure_problem",
    "derived_entry_price",
    "exit_goal",
    "extends_position",
    "is_due",
    "largest_size",
    "last_weekly_run",
    "new_sessions",
    "new_sessions_of_other",
    "price_is_acceptable",
    "sessions_held",
    "shares_for_capital",
    "to_tick",
    "used_up_by",
    "whole_shares",
]

_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


# ── Prices ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PriceSteps:
    """The step between two valid prices, which depends on the price."""

    ladder: tuple[tuple[Decimal, Decimal], ...]
    """The lowest price of each range and its step, in rising order."""

    def __post_init__(self) -> None:
        lowest = [price for price, _ in self.ladder]
        if not lowest or lowest != sorted(set(lowest)) or any(step <= _ZERO for _, step in self.ladder):
            msg = f"not a ladder of price steps: {self.ladder}"
            raise ValueError(msg)

    def at(self, price: Decimal) -> Decimal:
        """The step at *price*."""
        return next((step for lowest, step in reversed(self.ladder) if price >= lowest), self.ladder[0][1])


US_STEPS = PriceSteps(((_ZERO, Decimal("0.0001")), (Decimal(1), Decimal("0.01"))))
"""US stocks: cents, or hundredths of a cent below $1."""


def to_tick(price: Decimal, rounding: str = ROUND_HALF_UP, steps: PriceSteps = US_STEPS) -> Decimal:
    """Round a price to one that IBKR accepts."""
    step = steps.at(price)
    return (price / step).to_integral_value(rounding) * step


def derived_entry_price(action: str, last_close: Decimal, collar_pct: Decimal, steps: PriceSteps = US_STEPS) -> Decimal:
    """Limit of an entry at the open without a price of its own: at most *collar_pct* worse than the last close.

    See ``docs/design-notes.md`` #30.
    """
    collar = last_close * collar_pct / 100
    if action == "BUY":
        return to_tick(last_close + collar, ROUND_DOWN, steps)
    return to_tick(last_close - collar, ROUND_UP, steps)


@dataclass(frozen=True)
class StopEntryRule:
    """Limit and cost of an entry that waits for the price to reach a level (docs/specs/stop-entries/spec.md)."""

    limit_pct: Decimal | None
    """How far beyond its level such an entry may pay. ``None``: only the strategy's own limit counts."""
    reserve_pct: Decimal
    """What is set aside for a gap if a buy has no limit."""

    def limit(self, action: str, stop: Decimal, own: Decimal | None, steps: PriceSteps = US_STEPS) -> Decimal | None:
        """The worst price of the entry: the strategy's *own*, else one derived from the level, else ``None``."""
        if own is not None:
            return to_tick(own, steps=steps)
        return None if self.limit_pct is None else derived_entry_price(action, stop, self.limit_pct, steps)

    def cost(self, action: str, stop: Decimal, limit: Decimal | None) -> Decimal:
        """The most that one share counts for. A short sale brings at most its level."""
        if action != "BUY":
            return stop
        return limit if limit is not None else stop * (1 + self.reserve_pct / 100)

    def allows(self, action: str, stop: Decimal, limit: Decimal | None) -> bool:
        """Gate 8: whether the limit is close enough to the level."""
        if self.limit_pct is None:
            return True
        return limit is not None and price_is_acceptable(action, limit, stop, self.limit_pct / 100, at_the_open=True)


def price_is_acceptable(
    action: str, limit_price: Decimal, last_price: Decimal, max_ratio: Decimal, *, at_the_open: bool
) -> bool:
    """Gate 8: whether a limit is close enough to the last price.

    At the open only a worse price than the last close is limited.
    """
    if not at_the_open:
        deviation = abs(limit_price - last_price)
    elif action == "BUY":
        deviation = limit_price - last_price
    else:
        deviation = last_price - limit_price
    return deviation <= last_price * max_ratio


def brackets_fit(action: str, entry_price: Decimal, stop: Decimal, target: Decimal) -> bool:
    """Whether the stop-loss and the target lie on the right sides of the entry."""
    return stop < entry_price < target if action == "BUY" else target < entry_price < stop


def brackets_fit_entry(
    action: str, limit: Decimal | None, entry_stop: Decimal | None, stop: Decimal, target: Decimal
) -> bool:
    """The same for every price at which the entry can fill: from its level, if it has one, to its limit."""
    return all(brackets_fit(action, price, stop, target) for price in (entry_stop, limit) if price is not None)


# ── Sizes ────────────────────────────────────────────────────────────────────


def whole_shares(quantity: Decimal) -> Decimal:
    """Round a signed quantity towards zero to whole shares."""
    return quantity.to_integral_value(rounding=ROUND_DOWN)


def largest_size(price: Decimal, *, max_shares: Decimal, max_amounts: Collection[Decimal]) -> Decimal:
    """Gate 5: the most shares that one order may have, before rounding to whole shares."""
    if price <= _ZERO:
        return max_shares
    return min(max_shares, *(amount / price for amount in max_amounts))


def concentration_problem(exposure: Decimal, equity: Decimal | None, limit_pct: Decimal) -> str | None:
    """Gate 6: why this much exposure to one symbol is refused, or ``None``."""
    if equity is None or equity <= _ZERO:
        return "equity_unknown"
    return "concentration_limit" if exposure > equity * limit_pct / _HUNDRED else None


def used_up_by(problem: str, strategies: Iterable[str], *, but: str) -> str:
    """The reason of a refusal, with the strategies other than *but* that already use the limit, if there are any."""
    names = sorted({*strategies} - {but})
    return f"{problem}, already used by {', '.join(names)}" if names and problem != "equity_unknown" else problem


def currency_exposure_problem(
    held: Decimal, order: Decimal, pending: Iterable[Decimal], equity: Decimal | None, limit_pct: Decimal
) -> str | None:
    """Beside Gate 6: why an entry into something that depends on a foreign currency is refused, or ``None``.

    *held* is the net value that depends on this currency, *order* the signed
    value of the entry, and *pending* the signed values that working entries
    could add. Those of the other side do not count for or against the order,
    because they may never fill.
    """
    if equity is None or equity <= _ZERO:
        return "equity_unknown"
    side = 1 if order > _ZERO else -1
    after = side * (held + order) + sum((side * value for value in pending if side * value > _ZERO), _ZERO)
    return "currency_exposure_limit" if after > equity * limit_pct / _HUNDRED else None


def affordable_shares(free_capital: Decimal, price: Decimal) -> Decimal:
    """The whole shares that free capital pays for."""
    return Decimal(math.floor(max(free_capital, _ZERO) / price))


def shares_for_capital(
    side: int, share: Decimal, allocated: Decimal, last_close: Decimal, *, held: Decimal = _ZERO
) -> Decimal:
    """The signed position that *share* of the strategy's capital buys at the last close.

    A position that is *held* on that *side* (1 or -1) keeps its size.
    """
    return held if held * side > _ZERO else side * affordable_shares(allocated * share, last_close)


# ── From the held to the wanted position ─────────────────────────────────────


def extends_position(held: Decimal, wanted: Decimal) -> bool:
    """Whether getting from *held* to *wanted* opens a position or adds to it. Both are signed."""
    return held * wanted >= _ZERO and abs(wanted) > abs(held)


def exit_goal(held: Decimal, wanted: Decimal) -> Decimal:
    """Where an exit stops: at the smaller position, or at zero before the other side opens."""
    return wanted if held * wanted > _ZERO else _ZERO


# ── Days ─────────────────────────────────────────────────────────────────────


def is_due(frequency: str, day: date, *, weekly_day: int, past_sessions: Collection[date]) -> bool:
    """Whether a strategy with this frequency runs on *day*, which is a trading day.

    Weekly means the first session on or after *weekly_day* of that week
    (0 = Monday). Monthly means the first session of the month.
    """
    if frequency == "daily":
        return True
    weekly_first = day - timedelta(days=day.weekday() - weekly_day)
    first = weekly_first if frequency == "weekly" else day.replace(day=1)
    return first <= day and not any(first <= session < day for session in past_sessions)


def last_weekly_run(day: date, *, weekly_day: int, past_sessions: Collection[date]) -> date | None:
    """The newest of *past_sessions* before *day* on which weekly strategies ran, if they reach back that far."""
    before = sorted(session for session in past_sessions if session < day)
    return next(
        (
            session
            for session in reversed(before)
            if is_due("weekly", session, weekly_day=weekly_day, past_sessions=before)
        ),
        None,
    )


def new_sessions(frequency: str, day: date, *, weekly_day: int, past_sessions: Collection[date]) -> list[date]:
    """Sessions whose bars a strategy sees for the first time on *day*, on which it is due."""
    if frequency == "daily":
        return sorted(past_sessions)[-1:]
    if frequency == "weekly":
        first = day - timedelta(days=day.weekday() - weekly_day + 7)
    else:
        first = (day.replace(day=1) - timedelta(days=1)).replace(day=1)
    return sorted(session for session in past_sessions if session >= first)


def new_sessions_of_other(
    frequency: str, day: date, *, weekly_day: int, own_sessions: Collection[date], their_sessions: Collection[date]
) -> list[date]:
    """The same for a symbol that the strategy only reads, which may trade in another market.

    Both arguments hold sessions before *day*, which have all closed when a
    strategy decides on *day*. The newest of *their_sessions* is always
    included, because the strategy uses its bar again after a holiday there.
    """
    if frequency == "daily":
        newest = max(own_sessions)
        found = [session for session in their_sessions if session >= newest]
    else:
        found = new_sessions(frequency, day, weekly_day=weekly_day, past_sessions=their_sessions)
    return sorted({*found, *sorted(their_sessions)[-1:]})


def sessions_held(entry_day: date, past_sessions: Collection[date]) -> int:
    """Completed sessions of a position that was opened on *entry_day*, counting that day."""
    return sum(session >= entry_day for session in past_sessions)
