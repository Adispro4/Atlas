"""What holding the same funds, or cash, would have been worth on the days of a backtest (R80).

Analysis only, so ``float`` is used. Nothing is bought, and there are no costs
and no dividends.
"""

from __future__ import annotations

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence
    from datetime import date


__all__: list[str] = ["cash_growth", "holding_values", "portfolio_values"]

_DAYS_PER_YEAR = 365


def holding_values(
    prices: Mapping[str, Mapping[date, tuple[float, float]]],
    days: Sequence[date],
    capital: float,
    rate: Callable[[str, date], float],
) -> list[float]:
    """The value at each close of *capital* put into the symbols of *prices* in equal parts and held.

    *prices* holds the open and the close of each day that has a bar. Each part
    is bought at the first open of *days* that the symbol has, and is money
    until then. A day without a bar keeps the last close. *rate* gives what one
    unit of the price currency of a symbol is worth on a day, in the currency of
    *capital*.
    """
    if not prices:
        msg = "there is no symbol to hold"
        raise ValueError(msg)
    part = capital / len(prices)
    shares: dict[str, float] = {}
    last_close: dict[str, float] = {}
    values = []
    for day in days:
        total = 0.0
        for symbol, bars in prices.items():
            bar = bars.get(day)
            if bar is not None:
                opened, closed = bar
                if symbol not in shares:
                    shares[symbol] = part / (opened * rate(symbol, day))
                last_close[symbol] = closed
            total += shares[symbol] * last_close[symbol] * rate(symbol, day) if symbol in shares else part
        values.append(total)
    return values


def portfolio_values(capital: float, parts: Sequence[tuple[float, Sequence[float]]]) -> list[float]:
    """Each strategy's holding together with the rest of *capital* as money without interest.

    *parts* holds for each strategy the money put into its holding, and the
    values of that holding by day.
    """
    rest = capital - sum(invested for invested, _ in parts)
    return [rest + sum(day) for day in zip(*(values for _, values in parts), strict=True)]


def cash_growth(days: Sequence[date], rate_pct: float, capital: float, since: date) -> list[float]:
    """The value on each of *days* of *capital* that earns *rate_pct* a year from *since*, by calendar days."""
    yearly = 1 + rate_pct / 100
    return [capital * yearly ** ((day - since).days / _DAYS_PER_YEAR) for day in days]
