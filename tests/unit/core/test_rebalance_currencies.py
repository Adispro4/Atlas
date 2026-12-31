"""Rebalance sizes for symbols that trade in different currencies."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

import pytest

from src.core.rebalance import RebalanceOrders
from src.strategy.models import PortfolioTarget


@dataclass(frozen=True)
class Held:
    quantity: Decimal
    avg_entry_price: Decimal = Decimal(100)


def _target(**positions: float) -> PortfolioTarget:
    return PortfolioTarget(positions=positions, confidence=1.0, metadata={})


def test_each_symbol_is_sized_with_its_own_rate() -> None:
    orders = RebalanceOrders.compute(
        _target(AAPL=0.5, VUAG=0.5),
        {"AAPL": 100.0, "VUAG": 100.0},
        Decimal(10_000),
        {},
        "r1",
        {"AAPL": Decimal("0.8"), "VUAG": Decimal(1)},
    )
    assert {order.symbol: order.quantity for order in orders} == {"AAPL": Decimal(62), "VUAG": Decimal(50)}
    assert {order.limit_price for order in orders} == {Decimal(100)}


def test_the_rate_decides_between_buying_and_selling() -> None:
    orders = RebalanceOrders.compute(
        _target(AAPL=0.5, VUAG=0.5),
        {"AAPL": 100.0, "VUAG": 100.0},
        Decimal(10_000),
        {"AAPL": Held(Decimal(55)), "VUAG": Held(Decimal(55))},
        "r1",
        {"AAPL": Decimal("0.8")},
    )
    assert [(order.symbol, order.action, order.quantity) for order in orders] == [
        ("VUAG", "SELL", Decimal(5)),
        ("AAPL", "BUY", Decimal(7)),
    ]


def test_an_exit_sells_what_is_held_whatever_the_rate() -> None:
    orders = RebalanceOrders.compute(
        _target(),
        {"AAPL": 100.0},
        Decimal(10_000),
        {"AAPL": Held(Decimal(55))},
        "r1",
        {"AAPL": Decimal("0.8")},
    )
    assert [(order.action, order.quantity, order.limit_price) for order in orders] == [
        ("SELL", Decimal(55), Decimal(100))
    ]


@pytest.mark.parametrize(("held", "quantity"), [(0, 45), (20, 27)])
def test_a_buy_that_waits_for_a_level_is_sized_by_what_it_can_cost(held: int, quantity: int) -> None:
    positions = {"AAPL": Held(Decimal(held))} if held else {}
    (order,) = RebalanceOrders.compute(
        _target(AAPL=0.5), {"AAPL": 100.0}, Decimal(10_000), positions, "r1", {}, {"AAPL": Decimal(110)}
    )
    assert (order.action, order.quantity, order.target) == ("BUY", Decimal(quantity), Decimal(held + quantity))
    assert (order.cost, order.limit_price) == (Decimal(110), Decimal(100))


def test_a_sale_is_not_sized_by_an_entry_cost() -> None:
    (order,) = RebalanceOrders.compute(
        _target(AAPL=0.5),
        {"AAPL": 100.0},
        Decimal(10_000),
        {"AAPL": Held(Decimal(60))},
        "r1",
        {},
        {"AAPL": Decimal(110)},
    )
    assert (order.action, order.quantity, order.target) == ("SELL", Decimal(10), Decimal(50))
    assert (order.entry_cost, order.cost) == (None, Decimal(100))
