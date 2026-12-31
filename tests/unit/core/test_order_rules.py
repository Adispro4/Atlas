"""The shared order rules, by example and by property."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.order_rules import (
    PriceSteps,
    StopEntryRule,
    affordable_shares,
    brackets_fit,
    brackets_fit_entry,
    concentration_problem,
    derived_entry_price,
    exit_goal,
    extends_position,
    is_due,
    largest_size,
    last_weekly_run,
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


# ── Entries that wait for a level ────────────────────────────────────────────

_RULE = StopEntryRule(limit_pct=D(2), reserve_pct=D(5))
_OFF = StopEntryRule(limit_pct=None, reserve_pct=D(5))


@pytest.mark.parametrize(
    ("action", "level", "own", "expected"),
    [
        ("BUY", "100", None, "102.00"),
        ("BUY", "33.33", None, "33.99"),  # 33.9966, down towards the level
        ("SELL", "33.33", None, "32.67"),  # 32.6634, up towards the level
        ("BUY", "100", "101.5", "101.5"),
        ("SELL", "100", "99.25", "99.25"),
    ],
)
def test_the_limit_of_a_stop_entry(action: str, level: str, own: str | None, expected: str) -> None:
    assert _RULE.limit(action, D(level), None if own is None else D(own)) == D(expected)


def test_an_own_limit_is_put_on_a_price_step() -> None:
    steps = PriceSteps(((D(0), D("0.5")),))
    assert _RULE.limit("BUY", D(100), D("101.3"), steps) in (D("101.0"), D("101.5"))


@pytest.mark.parametrize("action", ["BUY", "SELL"])
def test_without_the_setting_only_an_own_limit_counts(action: str) -> None:
    assert _OFF.limit(action, D(100), None) is None
    assert _OFF.limit(action, D(100), D(100)) == D(100)


@pytest.mark.parametrize(
    ("action", "limit", "cost"),
    [("BUY", "102", "102"), ("BUY", None, "105"), ("SELL", "98", "100"), ("SELL", None, "100")],
)
def test_the_cost_of_a_stop_entry(action: str, limit: str | None, cost: str) -> None:
    assert _RULE.cost(action, D(100), None if limit is None else D(limit)) == D(cost)


@pytest.mark.parametrize(
    ("action", "limit", "allowed"),
    [
        ("BUY", "101", True),
        ("BUY", "102", True),
        ("BUY", "102.01", False),
        ("BUY", None, False),
        ("SELL", "99", True),
        ("SELL", "98", True),
        ("SELL", "97.99", False),
        ("SELL", None, False),
    ],
)
def test_a_limit_near_enough_to_the_level(action: str, limit: str | None, allowed: bool) -> None:
    assert _RULE.allows(action, D(100), None if limit is None else D(limit)) is allowed


@pytest.mark.parametrize("limit", ["150", None])
def test_without_the_setting_every_limit_is_allowed(limit: str | None) -> None:
    assert _OFF.allows("BUY", D(100), None if limit is None else D(limit))


@pytest.mark.parametrize(
    ("action", "limit", "level", "stop", "target", "fits"),
    [
        ("BUY", "102", None, "95", "110", True),
        ("BUY", "110", None, "95", "110", False),
        ("BUY", None, "100", "95", "110", True),
        ("BUY", None, "95", "95", "110", False),
        ("BUY", "102", "100", "95", "110", True),
        ("BUY", "102", "100", "101", "110", False),  # the stop-loss is above the level
        ("BUY", "102", "100", "95", "101", False),  # the target is below the limit
        ("SELL", "98", None, "105", "90", True),
        ("SELL", None, "100", "105", "90", True),
        ("SELL", "98", "100", "105", "90", True),
        ("SELL", "98", "100", "99", "90", False),  # the stop-loss is below the level
        ("SELL", "98", "100", "105", "99", False),  # the target is above the limit
    ],
)
def test_brackets_fit_entry(
    action: str, limit: str | None, level: str | None, stop: str, target: str, fits: bool
) -> None:
    prices = [None if price is None else D(price) for price in (limit, level)]
    assert brackets_fit_entry(action, prices[0], prices[1], D(stop), D(target)) is fits


_HOLIDAY = date(2026, 1, 19)  # a Monday
_SESSIONS = [date(2026, 1, day) for day in (5, 6, 7, 8, 9, 12, 13, 14, 15, 16, 20, 21)]


@pytest.mark.parametrize(
    ("day", "weekly_day", "expected"),
    [
        (date(2026, 1, 13), 0, date(2026, 1, 12)),  # the day after the run
        (date(2026, 1, 16), 0, date(2026, 1, 12)),
        (date(2026, 1, 12), 0, date(2026, 1, 5)),  # the run day itself gives the week before
        (date(2026, 1, 21), 0, date(2026, 1, 20)),  # Monday was a holiday
        (_HOLIDAY, 0, date(2026, 1, 12)),
        (date(2026, 1, 14), 2, date(2026, 1, 7)),
        (date(2026, 1, 15), 2, date(2026, 1, 14)),
    ],
)
def test_last_weekly_run(day: date, weekly_day: int, expected: date) -> None:
    assert last_weekly_run(day, weekly_day=weekly_day, past_sessions=_SESSIONS[::-1]) == expected


@pytest.mark.parametrize(
    ("day", "weekly_day", "sessions"),
    [
        (date(2026, 1, 13), 0, []),
        (date(2026, 1, 5), 0, _SESSIONS),  # nothing before the day
        (date(2026, 1, 9), 4, _SESSIONS),  # the calendar holds no Friday before it
    ],
)
def test_last_weekly_run_that_the_sessions_do_not_reach(day: date, weekly_day: int, sessions: list[date]) -> None:
    assert last_weekly_run(day, weekly_day=weekly_day, past_sessions=sessions) is None
