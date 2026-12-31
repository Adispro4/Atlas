"""The fill rule of stop entries, shared by the backtests and the dry run."""

from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.entry_fills import EntryFill, stop_entry_fill


D = Decimal
SLIP = D("0.001")


@pytest.mark.parametrize(
    ("limit", "opens", "high", "low", "expected"),
    [
        ("102", "98", "99", "95", None),  # never got there
        ("102", "98", "100", "95", EntryFill(D("100.1"), "trigger")),  # touched: triggered, plus slippage
        ("102", "101", "105", "95", EntryFill(D("101.101"), "open")),  # opened between stop and limit
        ("102", "102", "105", "95", EntryFill(D(102), "open")),  # slippage stops at the limit
        ("102", "109", "110", "103", None),  # opened beyond the limit and stayed there
        ("102", "109", "110", "102", None),  # came back to the limit only, others may be ahead in the queue
        ("102", "109", "110", "101.95", None),  # less than the slippage below the limit
        ("102", "109", "110", "101.8", EntryFill(D(102), "return")),
        ("100", "99", "101", "95", EntryFill(D(100), "trigger")),  # limit at the stop
        (None, "109", "110", "105", EntryFill(D("109.109"), "open")),  # any price
        (None, "98", "101", "95", EntryFill(D("100.1"), "trigger")),
    ],
)
def test_a_buy_stop_at_100(limit: str | None, opens: str, high: str, low: str, expected: EntryFill | None) -> None:
    worst = D(limit) if limit is not None else None
    fill = stop_entry_fill("BUY", D(100), worst, opens=D(opens), high=D(high), low=D(low), slippage=SLIP)
    assert fill == expected


@pytest.mark.parametrize(
    ("opens", "high", "low", "expected"),
    [
        ("102", "105", "101", None),
        ("102", "105", "100", EntryFill(D("99.9"), "trigger")),
        ("99", "105", "95", EntryFill(D("98.901"), "open")),
        ("90", "98", "85", None),  # beyond the limit of 98, and only touched it
        ("90", "98.2", "85", EntryFill(D(98), "return")),
    ],
)
def test_a_short_sale_at_100_mirrors_it(opens: str, high: str, low: str, expected: EntryFill | None) -> None:
    fill = stop_entry_fill("SELL", D(100), D(98), opens=D(opens), high=D(high), low=D(low), slippage=SLIP)
    assert fill == expected


def test_without_slippage_a_touch_of_the_limit_is_still_not_enough() -> None:
    bar = {"opens": D(109), "high": D(110)}
    assert stop_entry_fill("BUY", D(100), D(102), low=D(102), slippage=D(0), **bar) is None
    assert stop_entry_fill("BUY", D(100), D(102), low=D("101.99"), slippage=D(0), **bar) is not None


prices = st.decimals(min_value=1, max_value=1000, places=2)


@given(
    action=st.sampled_from(["BUY", "SELL"]),
    stop=prices,
    room=st.none() | st.decimals(min_value=0, max_value=50, places=2),
    bar=st.tuples(prices, prices, prices),
    slippage=st.decimals(min_value=0, max_value="0.01", places=4),
)
def test_never_better_than_the_stop_or_the_bar_and_never_worse_than_the_limit(
    action: str, stop: Decimal, room: Decimal | None, bar: tuple[Decimal, Decimal, Decimal], slippage: Decimal
) -> None:
    sign = 1 if action == "BUY" else -1
    limit = None if room is None else max(stop + sign * room, D("0.01"))
    low, opens, high = sorted(bar)
    fill = stop_entry_fill(action, stop, limit, opens=opens, high=high, low=low, slippage=slippage)
    reached = high >= stop if action == "BUY" else low <= stop
    if fill is None:
        assert not reached or limit is not None
        return
    assert reached
    assert sign * fill.price >= sign * stop
    assert low * (1 - slippage) - 1 <= fill.price <= high * (1 + slippage) + 1
    if limit is not None:
        assert sign * fill.price <= sign * limit
    if fill.moment == "open":
        assert sign * opens >= sign * stop
        assert limit is not None or sign * fill.price >= sign * opens
