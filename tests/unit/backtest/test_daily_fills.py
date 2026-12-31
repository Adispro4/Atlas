"""Fill prices on hand-made daily bars."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

import pytest

from src.backtest.daily_fills import CommissionRule, DayBar, FillRule
from src.core.config import TransactionCostConfig


if TYPE_CHECKING:
    from src.core.entry_fills import EntryMoment


RULE = FillRule(slippage_bps=10)  # 0.1%, or 0.10 at a price of 100


def bar(open_: str, high: str, low: str, close: str) -> DayBar:
    return DayBar(date(2026, 1, 5), Decimal(open_), Decimal(high), Decimal(low), Decimal(close))


@pytest.mark.parametrize(("action", "price"), [("BUY", "100.1"), ("SELL", "99.9")])
def test_market_order_at_the_open_pays_slippage(action: str, price: str) -> None:
    assert RULE.at_open(action, bar("100", "110", "90", "105")) == Decimal(price)


@pytest.mark.parametrize(
    ("action", "limit", "price"),
    [
        ("BUY", "102", "100.1"),
        ("BUY", "100.05", "100.05"),  # slippage never goes beyond the limit
        ("BUY", "100", "100"),
        ("BUY", "99.99", None),
        ("SELL", "98", "99.9"),
        ("SELL", "99.95", "99.95"),
        ("SELL", "100.01", None),
    ],
)
def test_limit_at_the_open(action: str, limit: str, price: str | None) -> None:
    assert RULE.limit_at_open(action, Decimal(limit), bar("100", "110", "90", "105")) == (price and Decimal(price))


@pytest.mark.parametrize(
    ("action", "limit", "filled"),
    [
        ("BUY", "90", False),
        ("BUY", "90.05", False),
        ("BUY", "90.1", True),
        ("SELL", "110", False),
        ("SELL", "109.8", True),
    ],
)
def test_limit_during_the_day_needs_more_than_a_touch(action: str, limit: str, filled: bool) -> None:
    price = RULE.limit_after_open(action, Decimal(limit), bar("100", "110", "90", "105"))
    assert price == (Decimal(limit) if filled else None)


@pytest.mark.parametrize(
    ("action", "stop", "price"),
    [
        ("SELL", "89.99", None),
        ("SELL", "90", "89.91"),  # a touch is enough for a stop-loss
        ("SELL", "95", "94.905"),
        ("SELL", "101", "99.9"),  # opened beyond it
        ("BUY", "110.01", None),
        ("BUY", "110", "110.11"),
        ("BUY", "99", "100.1"),
    ],
)
def test_stop(action: str, stop: str, price: str | None) -> None:
    assert RULE.stop(action, Decimal(stop), bar("100", "110", "90", "105")) == (price and Decimal(price))


@pytest.mark.parametrize(("action", "stop", "price"), [("SELL", "101", "100.899"), ("BUY", "99", "99.099")])
def test_the_open_does_not_count_for_a_stop_whose_entry_came_later(action: str, stop: str, price: str) -> None:
    """A buy stop at 103 with a stop-loss at 101 fills after an open of 100, so the stop-loss does not fill at 100."""
    assert RULE.stop(action, Decimal(stop), bar("100", "110", "90", "105"), entered="trigger") == Decimal(price)


@pytest.mark.parametrize(
    ("action", "target", "entered", "price"),
    [
        ("SELL", "110", "open", None),
        ("SELL", "109", "open", "109"),
        ("SELL", "99", "open", "100"),  # opened beyond it, which is better
        ("SELL", "109", "return", None),  # the high may have come before the entry
        ("SELL", "104", "return", "104"),
        ("BUY", "90", "open", None),
        ("BUY", "91", "open", "91"),
        ("BUY", "101", "open", "100"),
        ("BUY", "91", "return", None),
        ("SELL", "109", "trigger", "109"),  # the price rose to the entry first, then on to the target
        ("SELL", "110", "trigger", None),
        ("BUY", "91", "trigger", "91"),
    ],
)
def test_target(action: str, target: str, entered: EntryMoment, price: str | None) -> None:
    result = RULE.target(action, Decimal(target), bar("100", "110", "90", "105"), entered=entered)
    assert result == (price and Decimal(price))


@pytest.mark.parametrize(
    ("config", "quantity", "price", "cost"),
    [
        (TransactionCostConfig(rate=0.005, minimum=1.0, maximum_pct=0.5), "1000", "50", "5"),
        (TransactionCostConfig(rate=0.005, minimum=1.0, maximum_pct=0.5), "10", "50", "1"),
        (TransactionCostConfig(rate=0.005, minimum=1.0, maximum_pct=0.5), "1", "50", "0.25"),
        (TransactionCostConfig(rate=0.005, minimum=1.0, maximum_pct=0), "1", "50", "1"),
        (TransactionCostConfig(model="basis_points", rate=5, minimum=1.0, maximum_pct=0.5), "1000", "50", "25"),
    ],
)
def test_commission(config: TransactionCostConfig, quantity: str, price: str, cost: str) -> None:
    assert CommissionRule(config).commission(Decimal(quantity), Decimal(price)) == Decimal(cost)
