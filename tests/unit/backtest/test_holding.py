"""Holding and cash beside a backtest (R80), with values worked out by hand."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from src.backtest.holding import cash_growth, holding_values, portfolio_values


ONE, TWO, THREE = date(2026, 3, 2), date(2026, 3, 3), date(2026, 3, 4)
DAYS = [ONE, TWO, THREE]


def same_currency(_symbol: str, _day: date) -> float:
    return 1.0


def test_one_symbol_is_bought_at_the_first_open_and_held() -> None:
    prices = {"AAA": {ONE: (10.0, 11.0), TWO: (12.0, 12.0), THREE: (11.0, 9.0)}}
    # 100 shares for 1,000 at 10
    assert holding_values(prices, DAYS, 1000.0, same_currency) == pytest.approx([1100.0, 1200.0, 900.0])


def test_a_symbol_that_starts_later_is_money_until_its_first_open() -> None:
    prices = {
        "AAA": {ONE: (10.0, 11.0), TWO: (11.0, 12.0), THREE: (12.0, 13.0)},
        "BBB": {TWO: (20.0, 25.0), THREE: (25.0, 30.0)},
    }
    # 50 shares of AAA, and 500 as money until 25 shares of BBB
    assert holding_values(prices, DAYS, 1000.0, same_currency) == pytest.approx([1050.0, 1225.0, 1400.0])


def test_a_day_without_a_bar_keeps_the_last_close_at_the_rate_of_that_day() -> None:
    prices = {"AAA": {ONE: (10.0, 11.0), THREE: (11.0, 12.0)}}
    rates = {ONE: 1.0, TWO: 2.0, THREE: 1.0}
    values = holding_values(prices, DAYS, 1000.0, lambda _symbol, day: rates[day])
    assert values == pytest.approx([1100.0, 2200.0, 1200.0])


def test_a_symbol_without_any_bar_stays_money() -> None:
    prices = {"AAA": {ONE: (10.0, 11.0)}, "BBB": {}}
    assert holding_values(prices, [ONE], 1000.0, same_currency) == pytest.approx([1050.0])


def test_a_price_in_pounds_and_one_in_dollars_at_the_rate_of_each_day() -> None:
    # Dollars that one pound buys
    pound = {ONE: 1.2, TWO: 1.3, THREE: 1.1}
    flat = {"AAA": dict.fromkeys(DAYS, (10.0, 10.0))}

    in_dollars = holding_values(flat, DAYS, 1200.0, lambda _symbol, day: pound[day])
    in_pounds = holding_values(flat, DAYS, 1000.0, lambda _symbol, day: 1 / pound[day])

    assert in_dollars == pytest.approx([1200.0, 1300.0, 1100.0])
    assert in_pounds == pytest.approx([1000.0, 1000.0 * 1.2 / 1.3, 1000.0 * 1.2 / 1.1])


def test_without_a_symbol_there_is_nothing_to_hold() -> None:
    with pytest.raises(ValueError, match="no symbol"):
        holding_values({}, DAYS, 1000.0, same_currency)


def test_a_portfolio_keeps_the_rest_as_money() -> None:
    parts = [(500.0, [550.0, 450.0]), (200.0, [220.0, 240.0])]
    assert portfolio_values(1000.0, parts) == pytest.approx([1070.0, 990.0])


def test_cash_grows_by_the_calendar_days() -> None:
    since = date(2025, 1, 1)
    days = [since + timedelta(days=365), since + timedelta(days=730)]
    assert cash_growth(days, 10.0, 1000.0, since) == pytest.approx([1100.0, 1210.0])
    # A weekend earns as much as two days of the week.
    friday, monday = date(2026, 3, 6), date(2026, 3, 9)
    [value] = cash_growth([monday], 4.0, 1.0, friday)
    assert value == pytest.approx(1.04 ** (3 / 365))
    assert cash_growth(days, 0.0, 1000.0, since) == [1000.0, 1000.0]
