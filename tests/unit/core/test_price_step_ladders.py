"""Price steps that depend on the price: at each boundary, and with coarse steps."""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_UP, Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from src.core.order_rules import US_STEPS, PriceSteps, derived_entry_price, to_tick


_LONDON = PriceSteps(
    ((Decimal(0), Decimal("0.0001")), (Decimal(10), Decimal("0.005")), (Decimal(100), Decimal("0.02")))
)


@pytest.mark.parametrize(
    ("price", "step"),
    [("0", "0.0001"), ("0.9999", "0.0001"), ("1", "0.01"), ("1.0001", "0.01")],
)
def test_us_steps_change_at_one_dollar(price: str, step: str) -> None:
    assert US_STEPS.at(Decimal(price)) == Decimal(step)


@pytest.mark.parametrize(
    ("price", "rounded"),
    [
        ("9.99994", "9.9999"),
        ("9.99999", "10.0000"),  # rounds up onto the boundary
        ("10", "10"),
        ("10.0024", "10.000"),
        ("10.0025", "10.005"),  # half a step goes up
        ("99.997", "99.995"),
        ("100", "100"),
        ("100.009", "100.00"),
        ("100.01", "100.02"),
    ],
)
def test_each_range_has_its_own_step(price: str, rounded: str) -> None:
    assert to_tick(Decimal(price), steps=_LONDON) == Decimal(rounded)


def test_a_step_that_is_not_a_power_of_ten() -> None:
    steps = PriceSteps(((Decimal(0), Decimal("0.0025")),))
    assert to_tick(Decimal("109.751"), steps=steps) == Decimal("109.75")
    assert to_tick(Decimal("109.7513"), ROUND_UP, steps) == Decimal("109.7525")
    assert to_tick(Decimal("109.7524"), ROUND_DOWN, steps) == Decimal("109.75")


@pytest.mark.parametrize(("action", "limit"), [("BUY", "102.0"), ("SELL", "98.5")])
def test_a_derived_entry_rounds_towards_the_last_close(action: str, limit: str) -> None:
    half = PriceSteps(((Decimal(0), Decimal("0.5")),))
    # 100.3 and 2%: at most 102.306 to buy, at least 98.294 to sell
    assert derived_entry_price(action, Decimal("100.3"), Decimal(2), half) == Decimal(limit)


@pytest.mark.parametrize(
    "ladder",
    [
        (),
        ((Decimal(1), Decimal("0.01")), (Decimal(0), Decimal("0.0001"))),
        ((Decimal(0), Decimal("0.01")), (Decimal(0), Decimal("0.02"))),
        ((Decimal(0), Decimal(0)),),
        ((Decimal(0), Decimal("0.01")), (Decimal(1), Decimal("-0.01"))),
    ],
)
def test_a_ladder_that_is_empty_unsorted_or_has_no_step_is_refused(ladder: tuple[tuple[Decimal, Decimal], ...]) -> None:
    with pytest.raises(ValueError, match="not a ladder"):
        PriceSteps(ladder)


@given(st.decimals("0.0001", "100000", places=5), st.sampled_from([US_STEPS, _LONDON]))
def test_a_rounded_price_is_a_step_and_at_most_half_a_step_away(price: Decimal, steps: PriceSteps) -> None:
    rounded = to_tick(price, steps=steps)
    step = steps.at(price)
    assert rounded % step == 0
    assert abs(rounded - price) <= step / 2
