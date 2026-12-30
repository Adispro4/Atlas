"""Exchange rates, conversion and the split of profit."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.currency import ExchangeRates, MissingRateError, Rate, split_profit


D = Decimal
FRIDAY, MONDAY = date(2026, 12, 18), date(2026, 12, 21)


@pytest.fixture
def rates() -> ExchangeRates:
    return ExchangeRates({("GBP", "USD"): {MONDAY: D("1.25"), FRIDAY: D("1.28")}})


def test_the_last_known_rate_counts(rates: ExchangeRates) -> None:
    assert rates.rate("GBP", "USD", date(2026, 12, 20)) == Rate(D("1.28"), FRIDAY)
    assert rates.rate("GBP", "USD", MONDAY) == Rate(D("1.25"), MONDAY)
    assert rates.rate("GBP", "USD", date(2027, 6, 1)) == Rate(D("1.25"), MONDAY)


def test_the_reverse_pair_and_the_same_currency(rates: ExchangeRates) -> None:
    assert rates.convert(D(1000), "USD", "GBP", MONDAY) == D(800)
    assert rates.convert(D(1000), "GBP", "GBP", date(1990, 1, 1)) == D(1000)


@pytest.mark.parametrize("pair", [("GBP", "USD"), ("USD", "GBP"), ("EUR", "GBP")])
def test_a_missing_rate_is_an_error(rates: ExchangeRates, pair: tuple[str, str]) -> None:
    with pytest.raises(MissingRateError, match="on or before 2026-12-17"):
        rates.rate(*pair, date(2026, 12, 17))


@pytest.mark.parametrize("value", ["0", "-1.2", "NaN"])
def test_impossible_rates_are_refused(value: str) -> None:
    with pytest.raises(ValueError, match="GBP.USD on 2026-12-18"):
        ExchangeRates({("GBP", "USD"): {FRIDAY: D(value)}})


def test_split_of_a_profit() -> None:
    # 10 shares from 100 to 110 dollars, while a dollar went from 0.80 to 0.75 pounds.
    profit = split_profit(D(10), D(100), D(110), D("0.80"), D("0.75"))
    assert (profit.price, profit.currency, profit.total) == (80, -55, 25)


_amounts = st.decimals("0.01", "10000", places=2)
_rates = st.decimals("0.1", "10", places=4)


@given(st.integers(-1000, 1000).map(D), _amounts, _amounts, _rates, _rates)
def test_the_parts_add_up_to_the_whole(quantity: D, entry: D, price: D, entry_rate: D, rate: D) -> None:
    profit = split_profit(quantity, entry, price, entry_rate, rate)
    assert profit.total == quantity * (price * rate - entry * entry_rate)
