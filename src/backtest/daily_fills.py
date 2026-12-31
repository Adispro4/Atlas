"""Whether and at what price an order fills on one daily bar.

A daily bar hides the path of the price within the day, so where it leaves a
doubt the worse outcome is assumed: a limit fills only if the price went
beyond it, a stop-loss fills with slippage, and it goes before a target.
*action* is always that of the order, ``BUY`` or ``SELL``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.core.entry_fills import stop_entry_fill, worse_price
from src.core.precision import to_execution_decimal


if TYPE_CHECKING:
    from datetime import date
    from decimal import Decimal

    from src.core.config import TransactionCostConfig
    from src.core.entry_fills import EntryFill, EntryMoment


__all__: list[str] = ["CommissionRule", "DayBar", "FillRule"]


@dataclass(frozen=True)
class DayBar:
    """The prices of one session."""

    day: date
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


class FillRule:
    """Fill prices with a fixed slippage, given in hundredths of a percent."""

    def __init__(self, slippage_bps: float) -> None:
        self._slippage = to_execution_decimal(slippage_bps) / 10_000

    def at_open(self, action: str, bar: DayBar) -> Decimal:
        """A market order in the opening auction."""
        return self._worse(action, bar.open)

    def limit_at_open(self, action: str, limit: Decimal, bar: DayBar) -> Decimal | None:
        """A limit order at the open. It never pays more than its limit."""
        if not _reaches(action, bar.open, limit):
            return None
        price = self._worse(action, bar.open)
        return min(price, limit) if action == "BUY" else max(price, limit)

    def limit_after_open(self, action: str, limit: Decimal, bar: DayBar) -> Decimal | None:
        """A limit order that did not fill at the open. A touch of the limit is not enough."""
        best = bar.low if action == "BUY" else bar.high
        return limit if _reaches(action, best, self._better(action, limit)) else None

    def stop_entry(self, action: str, stop: Decimal, limit: Decimal | None, bar: DayBar) -> EntryFill | None:
        """An entry that waits for the price to reach *stop*. *limit* is the worst price it accepts."""
        return stop_entry_fill(action, stop, limit, opens=bar.open, high=bar.high, low=bar.low, slippage=self._slippage)

    def stop(self, action: str, stop: Decimal, bar: DayBar, *, entered: EntryMoment = "open") -> Decimal | None:
        """A stop-loss. *entered* is when an entry on this day filled: what may have come after it counts."""
        if entered == "open" and _reaches(_opposite(action), bar.open, stop):
            return self._worse(action, bar.open)
        worst = bar.high if action == "BUY" else bar.low
        return self._worse(action, stop) if _reaches(_opposite(action), worst, stop) else None

    def target(self, action: str, target: Decimal, bar: DayBar, *, entered: EntryMoment = "open") -> Decimal | None:
        """A target. *entered* is when an entry on this day filled: only what certainly came after it counts."""
        if entered == "return":
            return target if _reaches(action, bar.close, self._better(action, target)) else None
        if entered == "open" and _reaches(action, bar.open, target):
            return bar.open
        return self.limit_after_open(action, target, bar)

    def _worse(self, action: str, price: Decimal) -> Decimal:
        return worse_price(action, price, self._slippage)

    def _better(self, action: str, price: Decimal) -> Decimal:
        return price * (1 - self._slippage) if action == "BUY" else price * (1 + self._slippage)


class CommissionRule:
    """Commission of one order in the currency of its price, from the cost settings."""

    def __init__(self, config: TransactionCostConfig) -> None:
        self._by_value = config.model == "basis_points"
        self._rate = to_execution_decimal(config.rate)
        self._minimum = to_execution_decimal(config.minimum)
        self._maximum_share = to_execution_decimal(config.maximum_pct) / 100

    def commission(self, quantity: Decimal, price: Decimal) -> Decimal:
        """What an order of this size costs. The maximum goes before the minimum."""
        value = abs(quantity) * price
        cost = max(value * self._rate / 10_000 if self._by_value else abs(quantity) * self._rate, self._minimum)
        return min(cost, value * self._maximum_share) if self._maximum_share else cost


def _reaches(action: str, price: Decimal, limit: Decimal) -> bool:
    """Whether *price* is at least as good as *limit* for this side."""
    return price <= limit if action == "BUY" else price >= limit


def _opposite(action: str) -> str:
    return "SELL" if action == "BUY" else "BUY"
