"""VirtualLedger and equity with exchange rates."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from decimal import Decimal
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from src.core.currency import NO_PROFIT, VIEW_CURRENCIES, Profit
from src.execution.orders.execution import VirtualLedger, VirtualPosition
from src.execution.orders.prices import PriceBook
from src.execution.orders.risk import TickBasedEquityProvider


if TYPE_CHECKING:
    from collections.abc import Mapping


NOW = datetime(2026, 12, 29, 15, tzinfo=UTC)
ZERO = Decimal(0)
TOLERANCE = Decimal("1e-12")


class Rates:
    """AAPL trades in dollars and VUAG in pounds. ``pound`` is what a pound costs in dollars."""

    def __init__(self, pound: str = "1.25") -> None:
        self.pound = Decimal(pound)

    def currency_of(self, symbol: str) -> str:
        return {"VUAG": "GBP"}.get(symbol, "USD")

    def in_views(self, currency: str) -> Mapping[str, Decimal]:
        if currency == "USD":
            return {"GBP": Decimal(1) / self.pound, "USD": Decimal(1)}
        return {"GBP": Decimal(1), "USD": self.pound}


def _fill(ledger: VirtualLedger, quantity: int | str, price: int | str, symbol: str = "AAPL") -> VirtualPosition:
    return ledger.on_fill(
        strategy_name="s",
        symbol=symbol,
        fill_qty=Decimal(quantity),
        fill_price=Decimal(price),
        perm_id=1,
        timestamp=NOW,
    )


def _mark(ledger: VirtualLedger, price: int | str) -> None:
    ledger.mark_to_market(lambda _symbol: Decimal(price))


def _close_to(actual: Decimal, expected: Decimal | str | int) -> bool:
    return abs(actual - Decimal(expected)) <= TOLERANCE


def _is(profit: Profit, price: str, currency: str) -> bool:
    return _close_to(profit.price, price) and _close_to(profit.currency, currency)


def test_held_dollar_position_splits_into_price_and_currency_in_pounds() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    _mark(ledger, 110)
    rates.pound = Decimal("1.60")

    pounds = ledger.valuation("s", "GBP")
    assert _is(pounds.unrealized, "80", "-192.5")  # 10*10*0.8 and 10*110*(0.625-0.8)
    assert _close_to(pounds.unrealized.total, 10 * 110 * Decimal("0.625") - 10 * 100 * Decimal("0.8"))
    assert pounds.realized == NO_PROFIT
    assert _close_to(pounds.market_value, "687.5")
    assert _close_to(pounds.exposure, "687.5")
    assert pounds.open_positions == 1

    dollars = ledger.valuation("s", "USD")
    assert _is(dollars.unrealized, "100", "0")
    assert dollars.market_value == Decimal(1100)


def test_pound_position_has_currency_profit_only_in_the_dollar_view() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    position = _fill(ledger, 10, 100, "VUAG")
    assert position.currency == "GBP"
    _mark(ledger, 110)
    rates.pound = Decimal("1.60")
    assert _is(ledger.valuation("s", "GBP").unrealized, "100", "0")
    assert _is(ledger.valuation("s", "USD").unrealized, "125", "385")  # 10*10*1.25 and 10*110*0.35


def test_closed_position_no_longer_changes_with_the_rate() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    rates.pound = Decimal("1.60")
    _fill(ledger, -10, 110)
    before = ledger.valuation("s", "GBP")
    rates.pound = Decimal("2")
    after = ledger.valuation("s", "GBP")

    assert after == before
    assert _is(after.realized, "80", "-192.5")
    assert after.unrealized == NO_PROFIT
    assert after.market_value == after.exposure == ZERO
    assert after.open_positions == 0
    assert _is(ledger.valuation("s", "USD").realized, "100", "0")


def test_adding_weights_the_entry_rate_by_cost() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    rates.pound = Decimal("2")
    position = _fill(ledger, 10, 300)
    assert position.entry_rates is not None
    assert _close_to(position.entry_rates["GBP"], Decimal(1000 * Decimal("0.8") + 3000 * Decimal("0.5")) / 4000)
    assert position.entry_rates["USD"] == Decimal(1)
    assert position.avg_entry_price == Decimal(200)


def test_partial_exit_takes_the_oldest_entry_and_its_rate() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    rates.pound = Decimal("2")
    _fill(ledger, 10, 300)
    rates.pound = Decimal("1.60")
    position = _fill(ledger, -5, 200)

    assert _is(ledger.valuation("s", "GBP").realized, "400", "-175")  # 5*100*0.8 and 5*200*(0.625-0.8)
    assert position.quantity == Decimal(15)
    assert position.entry_rates is not None
    assert _close_to(position.entry_rates["GBP"], Decimal(500 * Decimal("0.8") + 3000 * Decimal("0.5")) / 3500)


def test_short_position_gains_when_the_dollar_falls() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, -10, 100)
    _mark(ledger, 90)
    rates.pound = Decimal("1.60")
    pounds = ledger.valuation("s", "GBP")
    assert _is(pounds.unrealized, "80", "157.5")  # -10*-10*0.8 and -10*90*(0.625-0.8)
    assert _close_to(pounds.market_value, "-562.5")
    assert _close_to(pounds.exposure, "562.5")


def test_reversal_closes_at_the_old_rate_and_opens_at_the_new_one() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    rates.pound = Decimal("1.60")
    position = _fill(ledger, -15, 110)

    assert position.quantity == Decimal(-5)
    assert position.entry_rates is not None
    assert _close_to(position.entry_rates["GBP"], "0.625")
    assert _is(ledger.valuation("s", "GBP").realized, "80", "-192.5")
    assert _is(ledger.valuation("s", "GBP").unrealized, "0", "0")
    rates.pound = Decimal("2")
    assert _is(ledger.valuation("s", "GBP").unrealized, "0", "68.75")  # -5*110*(0.5-0.625)


def test_exposure_adds_long_and_short_while_the_market_value_nets_them() -> None:
    ledger = VirtualLedger(Rates("1.25"))
    _fill(ledger, 10, 100)
    _fill(ledger, -10, 50, "VUAG")
    pounds = ledger.valuation("s", "GBP")
    assert pounds.market_value == Decimal(300)
    assert pounds.exposure == Decimal(1300)
    assert pounds.open_positions == 2


def test_ledger_without_rates_counts_one_to_one() -> None:
    ledger = VirtualLedger()
    _fill(ledger, 10, 100)
    _fill(ledger, -5, 110)
    for view in VIEW_CURRENCIES:
        assert ledger.valuation("s", view).realized == Profit(Decimal(50), ZERO)


FILLS = st.lists(
    st.tuples(
        st.integers(min_value=-50, max_value=50).filter(bool),
        st.decimals(min_value="0.01", max_value="5000", places=2),
        st.decimals(min_value="0.8", max_value="2.5", places=4),
    ),
    min_size=1,
    max_size=12,
)


@settings(max_examples=200)
@given(
    fills=FILLS,
    symbol=st.sampled_from(["AAPL", "VUAG"]),
    mark=st.decimals(min_value="0.01", max_value="5000", places=2),
    pound=st.decimals(min_value="0.8", max_value="2.5", places=4),
)
def test_price_and_currency_profit_add_up_to_the_cash_flows(
    fills: list[tuple[int, Decimal, Decimal]], symbol: str, mark: Decimal, pound: Decimal
) -> None:
    rates = Rates()
    ledger = VirtualLedger(rates)
    cash = dict.fromkeys(VIEW_CURRENCIES, ZERO)
    held = ZERO
    currency = rates.currency_of(symbol)
    for quantity, price, fill_pound in fills:
        rates.pound = fill_pound
        for view, rate in rates.in_views(currency).items():
            cash[view] -= quantity * price * rate
        held += quantity
        _fill(ledger, quantity, str(price), symbol)
    rates.pound = pound
    ledger.mark_to_market(lambda _symbol: mark)

    for view, rate in rates.in_views(currency).items():
        result = ledger.valuation("s", view)
        total = result.realized.total + result.unrealized.total
        assert abs(total - (cash[view] + held * mark * rate)) <= Decimal("1e-12")
        if view == currency:
            assert result.realized.currency == result.unrealized.currency == ZERO


def _position(quantity: str = "20", price: str = "200", **changes: object) -> VirtualPosition:
    values: dict[str, object] = {
        "strategy_name": "s",
        "symbol": "AAPL",
        "side": "LONG" if Decimal(quantity) > 0 else "FLAT",
        "quantity": Decimal(quantity),
        "avg_entry_price": Decimal(price),
        "entry_time": NOW,
        "last_update_time": NOW,
        "perm_id": 1,
        "unrealized_pnl": ZERO,
        "realized_pnl": ZERO,
    }
    return VirtualPosition(**{**values, **changes})


def test_restoring_without_rates_takes_the_rate_of_today() -> None:
    ledger = VirtualLedger(Rates("1.25"))
    restored = ledger.restore_position(_position(realized_pnl=Decimal(100)))
    assert restored.entry_rates == {"GBP": Decimal("0.8"), "USD": Decimal(1)}
    assert restored.currency == "USD"
    assert ledger.get_position("s", "AAPL") == restored
    assert ledger.valuation("s", "GBP").realized == Profit(Decimal(80), ZERO)
    assert ledger.valuation("s", "USD").realized == Profit(Decimal(100), ZERO)


def test_restoring_with_entry_rates_and_no_lots_keeps_them() -> None:
    rates = Rates("1.60")
    ledger = VirtualLedger(rates)
    ledger.restore_position(_position(entry_rates={"GBP": Decimal("0.8"), "USD": Decimal(1)}))
    assert _is(ledger.valuation("s", "GBP").unrealized, "0", "-700")  # 20*200*(0.625-0.8)


def test_restoring_lots_keeps_the_rate_of_each_entry() -> None:
    rates = Rates("1.60")
    ledger = VirtualLedger(rates)
    old = {"GBP": Decimal("0.8"), "USD": Decimal(1)}
    new = {"GBP": Decimal("0.5"), "USD": Decimal(1)}
    realized = {"GBP": Profit(Decimal(7), Decimal(3)), "USD": Profit(Decimal(9), ZERO)}
    restored = ledger.restore_position(
        _position(realized_pnl=Decimal(1000)),
        [(Decimal(100), Decimal(10), old), (Decimal(300), Decimal(10), new)],
        realized,
    )
    assert restored.entry_rates is not None
    assert _close_to(restored.entry_rates["GBP"], "0.575")
    assert ledger.valuation("s", "GBP").realized == realized["GBP"]
    assert ledger.valuation("s", "USD").realized == realized["USD"]

    _fill(ledger, -10, 200)
    assert _is(ledger.valuation("s", "GBP").realized, "807", "-347")  # 7+10*100*0.8 and 3+10*200*(0.625-0.8)


def test_a_lot_without_rates_takes_those_of_the_position() -> None:
    ledger = VirtualLedger(Rates("1.60"))
    restored = ledger.restore_position(
        _position(entry_rates={"GBP": Decimal("0.8"), "USD": Decimal(1)}),
        [(Decimal(200), Decimal(20), None)],
    )
    assert restored.entry_rates == {"GBP": Decimal("0.8"), "USD": Decimal(1)}


def test_replacing_a_position_keeps_its_rates_and_its_realized_profit() -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 20, 200)
    _fill(ledger, -10, 210)
    taken = ledger.valuation("s", "GBP").realized
    rates.pound = Decimal("1.60")
    restored = ledger.restore_position(_position("5", realized_pnl=Decimal(100)))
    assert restored.entry_rates == {"GBP": Decimal("0.8"), "USD": Decimal(1)}
    assert ledger.valuation("s", "GBP").realized == taken


def test_restoring_a_flat_position_keeps_its_realized_profit_only() -> None:
    ledger = VirtualLedger(Rates("1.25"))
    realized = {"GBP": Profit(Decimal(5), ZERO), "USD": Profit(Decimal(6), ZERO)}
    ledger.restore_position(_position("0", "0", realized_pnl=Decimal(6)), None, realized)
    result = ledger.valuation("s", "GBP")
    assert (result.realized, result.exposure, result.open_positions) == (realized["GBP"], ZERO, 0)
    assert ledger.valuations("USD")["s"].realized == realized["USD"]


@pytest.mark.parametrize(("currency", "expected"), [("GBP", "9929.25"), ("USD", "10168")])
def test_equity_counts_in_the_base_currency_less_commissions(currency: str, expected: str) -> None:
    rates = Rates("1.25")
    ledger = VirtualLedger(rates)
    _fill(ledger, 10, 100)
    rates.pound = Decimal("1.60")
    _fill(ledger, -5, 110)
    prices = PriceBook(gateway=MagicMock())
    prices.update("AAPL", 124.0, NOW)
    provider = TickBasedEquityProvider(
        ledger, Decimal(10_000), currency=currency, prices=prices, total_commission=lambda: Decimal(2)
    )
    # GBP: 5*124*0.625 - 5*100*0.8 = -12.5 open, 5*110*0.625 - 5*100*0.8 = -56.25 closed
    # USD: 5*24 = 120 open, 5*10 = 50 closed
    assert _close_to(asyncio.run(provider.get_equity()), expected)
