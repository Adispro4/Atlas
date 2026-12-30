"""Exchange rates by day, conversion between currencies, and the split of profit into price and currency.

Shared by live trading and the strategy backtest. Pure arithmetic in
``Decimal``: whoever has the rates passes them in.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Mapping
    from datetime import date


__all__: list[str] = ["ExchangeRates", "MissingRateError", "Profit", "Rate", "split_profit"]

_ONE = Decimal(1)


class MissingRateError(LookupError):
    """No exchange rate is known for this pair on or before the day."""


@dataclass(frozen=True)
class Rate:
    """What one unit of a currency was worth in another, and the day the rate is from."""

    value: Decimal
    day: date


class ExchangeRates:
    """Daily rates of currency pairs.

    A pair is named as IBKR does: ``("GBP", "USD")`` holds the dollars that
    one pound buys. It also answers the reverse question.
    """

    def __init__(self, pairs: Mapping[tuple[str, str], Mapping[date, Decimal]]) -> None:
        self._pairs: dict[tuple[str, str], tuple[list[date], list[Decimal]]] = {}
        for pair, rates in pairs.items():
            wrong = [day for day, value in rates.items() if not value.is_finite() or value <= 0]
            if wrong:
                msg = f"The rate of {'.'.join(pair)} on {wrong[0]} is not a positive number"
                raise ValueError(msg)
            days = sorted(rates)
            self._pairs[pair] = days, [rates[day] for day in days]

    def rate(self, currency: str, into: str, day: date) -> Rate:
        """The rate of *day*, or the last one before it. Its age is for the caller to judge."""
        if currency == into:
            return Rate(_ONE, day)
        known = self._latest((currency, into), day)
        if known is not None:
            return known
        reverse = self._latest((into, currency), day)
        if reverse is not None:
            return Rate(_ONE / reverse.value, reverse.day)
        msg = f"No exchange rate from {currency} to {into} on or before {day}"
        raise MissingRateError(msg)

    def convert(self, amount: Decimal, currency: str, into: str, day: date) -> Decimal:
        """*amount* in another currency, at the rate of *day*."""
        return amount * self.rate(currency, into, day).value

    def _latest(self, pair: tuple[str, str], day: date) -> Rate | None:
        days, values = self._pairs.get(pair, ([], []))
        position = bisect_right(days, day)
        return Rate(values[position - 1], days[position - 1]) if position else None


@dataclass(frozen=True)
class Profit:
    """Profit in the base currency: what the price did, and what the exchange rate did."""

    price: Decimal
    currency: Decimal

    @property
    def total(self) -> Decimal:
        """Both parts together."""
        return self.price + self.currency


def split_profit(quantity: Decimal, entry_price: Decimal, price: Decimal, entry_rate: Decimal, rate: Decimal) -> Profit:
    """Split the profit of a position. *quantity* is negative for a short one.

    The parts add up to ``quantity * (price * rate - entry_price * entry_rate)``.
    The price part counts at the entry rate, the currency part on today's value.
    """
    return Profit(price=quantity * (price - entry_price) * entry_rate, currency=quantity * price * (rate - entry_rate))
