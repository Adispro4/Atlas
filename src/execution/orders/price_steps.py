"""The prices that IBKR accepts for each symbol."""

from __future__ import annotations

from decimal import Decimal
from typing import TYPE_CHECKING

from src.core.order_rules import US_STEPS, PriceSteps


if TYPE_CHECKING:
    from collections.abc import Callable

    from src.core.config import ListingConfig


_COARSE_PART = Decimal(2000)
"""An unknown step is taken to be at most this part of the price. For liquid funds in London it is 1/2,500 or finer."""


class PriceRules:
    """The price steps of every symbol: those of US stocks, or what IBKR's market rule says.

    Entries need the rule. Everything that closes or protects a position must
    go out without it too, and is then rounded to a power of ten: 112.3 and
    not 112.34. London's steps are 1, 2, 2.5 or 5 times a power of ten, so
    a larger power of ten fits all of them.
    """

    def __init__(self, listing: Callable[[str], ListingConfig]) -> None:
        self._listing = listing
        self._steps: dict[str, PriceSteps] = {}

    def update(self, symbol: str, steps: PriceSteps) -> None:
        """Remember what IBKR says about *symbol*."""
        self._steps[symbol] = steps

    def knows(self, symbol: str) -> bool:
        """Whether an entry may be sent."""
        return symbol in self._steps or self._listing(symbol).market == "US"

    def steps(self, symbol: str, price: Decimal) -> PriceSteps:
        """The steps of *symbol*. *price* is the one to round, in case they are unknown."""
        if symbol in self._steps:
            return self._steps[symbol]
        if self._listing(symbol).market == "US":
            return US_STEPS
        largest_expected = price / _COARSE_PART
        return PriceSteps(((Decimal(0), Decimal(1).scaleb(largest_expected.adjusted() + 1)),))
