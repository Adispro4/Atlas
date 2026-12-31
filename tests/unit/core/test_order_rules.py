"""The shared order rules, by example and by property."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.order_rules import (
    affordable_shares,
    brackets_fit,
    concentration_problem,
    derived_entry_price,
    exit_goal,
    extends_position,
    is_due,
    largest_size,
    new_sessions_of_other,
    price_is_acceptable,
    sessions_held,
    shares_for_capital,
    to_tick,
    whole_shares,
)


D = Decimal

_prices = st.decimals("0.01", "10000", places=4)
_shares = st.integers(-1000, 1000).map(D)


@pytest.mark.parametrize(
    ("action", "close", "expected"),
    [("BUY", "100", "102.00"), ("SELL", "100", "98.00"), ("BUY", "33.33", "33.99"), ("SELL", "33.33", "32.67")],
)
def test_derived_entry_price(action: str, close: str, expected: str) -> None:
    assert derived_entry_price(action, D(close), D(2)) == D(expected)


@given(st.sampled_from(["BUY", "SELL"]), _prices, st.decimals("0", "50", places=2))
def test_derived_entry_price_passes_its_own_gate(action: str, close: D, collar_pct: D) -> None:
    price = derived_entry_price(action, close, collar_pct)
    if to_tick(close) == close:
        assert price_is_acceptable(action, price, close, collar_pct / 100, at_the_open=True)


def test_only_a_worse_price_is_limited_at_the_open() -> None:
    ratio = D("0.02")
    assert price_is_acceptable("BUY", D(80), D(100), ratio, at_the_open=True)
    assert not price_is_acceptable("BUY", D(80), D(100), ratio, at_the_open=False)
    assert price_is_acceptable("SELL", D(130), D(100), ratio, at_the_open=True)
    assert price_is_acceptable("BUY", D(102), D(100), ratio, at_the_open=True)
    assert not price_is_acceptable("BUY", D("102.01"), D(100), ratio, at_the_open=True)


def test_brackets_fit() -> None:
    assert brackets_fit("BUY", D(100), stop=D(95), target=D(110))
    assert not brackets_fit("BUY", D(100), stop=D(100), target=D(110))
    assert brackets_fit("SELL", D(100), stop=D(105), target=D(90))
    assert not brackets_fit("SELL", D(100), stop=D(95), target=D(110))


def test_largest_size_is_the_strictest_limit() -> None:
    assert largest_size(D(100), max_shares=D(1000), max_amounts=(D(25000), D(50000))) == 250
    assert largest_size(D(100), max_shares=D(10), max_amounts=(D(25000),)) == 10
    assert largest_size(D(0), max_shares=D(10), max_amounts=(D(25000),)) == 10


def test_concentration() -> None:
    assert concentration_problem(D(20000), D(100000), D(20)) is None
    assert concentration_problem(D("20000.01"), D(100000), D(20)) == "concentration_limit"
    assert concentration_problem(D(1), None, D(20)) == "equity_unknown"
    assert concentration_problem(D(1), D(0), D(20)) == "equity_unknown"


@given(st.decimals("-1000", "1000000", places=2), _prices)
def test_affordable_shares_never_cost_more_than_the_free_capital(free: D, price: D) -> None:
    shares = affordable_shares(free, price)
    assert shares >= 0
    assert shares * price <= max(free, D(0))
    assert (shares + 1) * price > free


@given(_shares, _shares)
def test_every_change_is_an_extension_an_exit_or_nothing(held: D, wanted: D) -> None:
    if held == wanted:
        return
    goal = exit_goal(held, wanted)
    if extends_position(held, wanted):
        assert held == 0 or goal == wanted
    else:
        assert abs(goal) < abs(held)
        assert goal in (wanted, D(0))


def test_whole_shares_rounds_towards_zero() -> None:
    assert (whole_shares(D("2.9")), whole_shares(D("-2.9"))) == (2, -2)


@given(st.sampled_from([1, -1]), st.decimals("0.001", "1", places=3), st.decimals("0", "1000000", places=2), _prices)
def test_a_share_of_capital_is_never_exceeded(side: int, share: D, capital: D, price: D) -> None:
    shares = shares_for_capital(side, share, capital, price)
    assert shares * side >= 0
    assert shares == whole_shares(shares)
    assert abs(shares) * price <= capital * share < (abs(shares) + 1) * price


@pytest.mark.parametrize(("side", "held", "expected"), [(1, 7, 7), (-1, -7, -7), (1, -7, 50), (-1, 7, -50), (1, 0, 50)])
def test_a_position_on_the_same_side_keeps_its_size(side: int, held: int, expected: int) -> None:
    assert shares_for_capital(side, D("0.5"), D(10000), D(100), held=D(held)) == expected


def test_sessions_held_count_the_day_of_the_entry() -> None:
    sessions = [date(2026, 12, 23), date(2026, 12, 24), date(2026, 12, 28)]
    assert sessions_held(date(2026, 12, 24), sessions) == 2
    assert sessions_held(date(2026, 12, 29), sessions) == 0


def test_due_days() -> None:
    thursday, monday, tuesday = date(2026, 12, 31), date(2027, 1, 4), date(2027, 1, 5)
    past = {thursday}
    assert is_due("daily", tuesday, weekly_day=0, past_sessions=past)
    assert is_due("weekly", monday, weekly_day=0, past_sessions=past)
    assert not is_due("weekly", tuesday, weekly_day=0, past_sessions={thursday, monday})
    assert is_due("weekly", tuesday, weekly_day=0, past_sessions=past)  # Monday was a holiday
    assert is_due("monthly", monday, weekly_day=0, past_sessions=past)
    assert not is_due("monthly", tuesday, weekly_day=0, past_sessions={thursday, monday})


@pytest.mark.parametrize(
    ("frequency", "day", "own", "theirs", "expected"),
    [
        ("daily", 9, [7, 8], [7, 8], [8]),
        ("daily", 9, [4, 7], [4, 7, 8], [7, 8]),  # a holiday here: both are new
        ("daily", 9, [7, 8], [4, 7], [7]),  # a holiday there: its last bar is used again
        ("daily", 9, [7, 8], [], []),
        ("weekly", 14, [7, 8, 9, 10, 11], [4, 8, 9, 10, 11], [8, 9, 10, 11]),
        ("weekly", 14, [7, 8, 9, 10, 11], [3, 4], [4]),
    ],
)
def test_new_sessions_of_another_market(
    frequency: str, day: int, own: list[int], theirs: list[int], expected: list[int]
) -> None:
    """In September 2026, whose 7th is a Monday."""
    found = new_sessions_of_other(
        frequency,
        date(2026, 9, day),
        weekly_day=0,
        own_sessions=[date(2026, 9, one) for one in own],
        their_sessions={date(2026, 9, one) for one in theirs},
    )
    assert found == [date(2026, 9, one) for one in expected]
