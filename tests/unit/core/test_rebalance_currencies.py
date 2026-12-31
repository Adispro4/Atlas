"""Rebalance sizes for symbols that trade in different currencies."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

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
