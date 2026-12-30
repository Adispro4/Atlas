"""RiskGate and capital with amounts in the base currency."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from src.core.config import ExecutionConfig, ListingConfig, SystemConfig
from src.core.currency import NewestRate
from src.execution.orchestration.capital import CapitalAllocator
from src.execution.orders.execution import AuditedOrder, VirtualLedger
from src.execution.orders.rates import LiveRates
from src.execution.orders.risk import BracketPolicy, GateResult, RiskGate


ZERO = Decimal(0)


class Source:
    def __init__(self, rate: NewestRate | None) -> None:
        self.rate = rate

    async def newest_rate(self, contract: Any) -> NewestRate:
        assert self.rate is not None
        return self.rate


class Store:
    def load_rate(self, pair: tuple[str, str]) -> NewestRate | None:
        return None

    def save_rate(self, pair: tuple[str, str], rate: NewestRate) -> None:
        pass


def _config(**risk: Any) -> SystemConfig:
    return SystemConfig(
        risk={
            "per_strategy_max_notional": 1000,
            "per_strategy_max_contracts": 100,
            "max_position_size": 5000,
            "concentration_limit_pct": 30.0,
            **risk,
        },
        execution=ExecutionConfig(
            listings={"VUAG": ListingConfig(primary_exchange="LSEETF", currency="GBP", market="LONDON")}
        ),
        capital={"strategy_weights": {"s": 0.5}},
    )


def _rates(base: str = "GBP", age: timedelta = timedelta(0)) -> LiveRates:
    """A pound costs 1.25 dollars."""
    config = _config()
    rates = LiveRates(
        base,
        lambda symbol: config.execution.listing(symbol).currency,
        Source(NewestRate(Decimal("1.25"), datetime.now(UTC) - age)),
    )
    asyncio.run(rates.start(Store()))
    return rates


class Prices:
    def __init__(self, price: str) -> None:
        self.price = Decimal(price)

    def get_last_price(self, symbol: str) -> Decimal:
        return self.price


class Capital:
    def __init__(self) -> None:
        self.asked: list[Decimal] = []

    def check(self, strategy_name: str, notional: Decimal) -> bool:
        self.asked.append(notional)
        return True


def _gate(
    rates: LiveRates | None,
    *,
    config: SystemConfig | None = None,
    equity: str | None = None,
    capital: Any = None,
) -> RiskGate:
    return RiskGate(
        config=config or _config(),
        kill_switch_event=asyncio.Event(),
        capital_checker=capital,
        price_provider=Prices("100"),
        equity_provider=None if equity is None else lambda: Decimal(equity),
        rates=rates,
    )


def _evaluate(gate: RiskGate, **changes: Any) -> GateResult:
    now = datetime(2026, 12, 29, 18, tzinfo=UTC)
    values: dict[str, Any] = {
        "strategy_name": "s",
        "symbol": "AAPL",
        "action": "BUY",
        "quantity": Decimal(5),
        "limit_price": None,
        "last_price": Decimal(100),
        "bar_close_time": now - timedelta(seconds=5),
        "timeframe": "5 mins",
        "bracket_policy": BracketPolicy.MANDATORY,
        "stop_loss_price": Decimal(95),
        "take_profit_price": Decimal(110),
        "is_exit_order": False,
        "now_utc": now,
    }
    return gate.evaluate(**{**values, **changes})


def _order(symbol: str = "AAPL", quantity: float = 10.0, strategy: str = "s") -> AuditedOrder:
    return AuditedOrder(
        order_id=1,
        perm_id=1,
        strategy_name=strategy,
        symbol=symbol,
        action="BUY",
        quantity=quantity,
        filled_qty=0.0,
        status="Submitted",
        parent_id=None,
        limit_price=100.0,
        aux_price=None,
        order_type="LMT",
        timeframe="1 day",
    )


def _ledger(rates: LiveRates, quantity: int, symbol: str = "AAPL", price: int = 100) -> VirtualLedger:
    ledger = VirtualLedger(rates)
    ledger.on_fill(
        strategy_name="s",
        symbol=symbol,
        fill_qty=Decimal(quantity),
        fill_price=Decimal(price),
        perm_id=1,
        timestamp=datetime.now(UTC),
    )
    return ledger


@pytest.mark.parametrize(
    ("base", "symbol", "expected"),
    [("GBP", "AAPL", "12.5"), ("GBP", "VUAG", "10"), ("USD", "VUAG", "8"), ("USD", "AAPL", "10")],
)
def test_gate_5_sizes_in_the_base_currency(base: str, symbol: str, expected: str) -> None:
    result = _evaluate(_gate(_rates(base)), symbol=symbol, quantity=Decimal(20))
    assert result.outcome == "truncated"
    assert result.final_quantity == Decimal(expected)


def test_gate_5_uses_the_smaller_of_both_amounts_in_the_base_currency() -> None:
    gate = _gate(_rates(), config=_config(per_strategy_max_notional=9000, max_position_size=400))
    assert _evaluate(gate, quantity=Decimal(20)).final_quantity == Decimal(5)


def test_gate_6_boundary_in_the_base_currency() -> None:
    """5 ordered, 1 held and 1 working at 100 USD are 560 GBP: 30 per cent of 1866.67."""
    rates = _rates()
    ledger = _ledger(rates, 1)
    working = [_order(quantity=1.0, strategy="other")]
    passed = _evaluate(_gate(rates, equity="1867"), virtual_ledger=ledger, working_orders=working)
    refused = _evaluate(_gate(rates, equity="1866"), virtual_ledger=ledger, working_orders=working)
    assert passed.outcome == "accepted"
    assert (refused.outcome, refused.gate_number, refused.rejection_reason) == ("rejected", 6, "concentration_limit")


def test_gate_7_asks_for_order_and_working_orders_in_the_base_currency() -> None:
    capital = Capital()
    _evaluate(_gate(_rates(), capital=capital), working_orders=[_order("MSFT", 2.0)])
    assert capital.asked == [Decimal(560)]  # 5 * 80 + 2 * 80


@pytest.mark.parametrize(
    ("base", "symbol", "expected"), [("GBP", "AAPL", "800"), ("GBP", "VUAG", "1000"), ("USD", "VUAG", "1250")]
)
def test_pending_exposure_is_in_the_base_currency(base: str, symbol: str, expected: str) -> None:
    rates = _rates(base)
    pending = _gate(rates).pending_exposure([_order(symbol)], VirtualLedger(rates))
    assert pending == {("s", symbol): Decimal(expected)}


def test_without_rates_amounts_are_the_prices() -> None:
    assert _gate(None).pending_exposure([_order()], None) == {("s", "AAPL"): Decimal(1000)}


@pytest.mark.parametrize(("limit", "outcome"), [("100.50", "accepted"), ("100.51", "rejected")])
def test_gate_8_compares_prices_as_quoted(limit: str, outcome: str) -> None:
    """Against a price converted to 80 GBP every limit near 100 would be refused."""
    result = _evaluate(_gate(_rates()), limit_price=Decimal(limit))
    assert result.outcome == outcome
    assert result.gate_number == (10 if outcome == "accepted" else 8)


def test_an_old_rate_refuses_entries() -> None:
    result = _evaluate(_gate(_rates(age=timedelta(days=4, minutes=1))))
    assert (result.outcome, result.gate_number, result.rejection_reason) == ("rejected", 1, "exchange_rate_too_old")
    assert result.final_quantity == ZERO


def test_an_old_rate_lets_exits_pass() -> None:
    result = _evaluate(_gate(_rates(age=timedelta(days=30))), is_exit_order=True, action="SELL")
    assert result.outcome == "accepted"
    assert result.final_quantity == Decimal(5)


@pytest.mark.parametrize(("base", "symbol"), [("GBP", "VUAG"), ("USD", "AAPL")])
def test_an_old_rate_does_not_affect_the_base_currency(base: str, symbol: str) -> None:
    result = _evaluate(_gate(_rates(base, timedelta(days=30))), symbol=symbol)
    assert result.outcome == "accepted"


@pytest.mark.parametrize(("base", "expected"), [("GBP", "880"), ("USD", "1100")])
def test_capital_exposure_is_the_current_value_in_the_base_currency(base: str, expected: str) -> None:
    rates = _rates(base)
    ledger = _ledger(rates, 10)
    ledger.mark_to_market(lambda _symbol: Decimal(110))
    allocator = CapitalAllocator(config=_config(base_currency=base), ledger=ledger, kill_switch_event=asyncio.Event())
    allocator.update_account_equity(Decimal(4000))
    assert allocator.get_capital_summary("s").exposure == Decimal(expected)
    assert allocator.check("s", Decimal(2000) - Decimal(expected))
    assert not allocator.check("s", Decimal(2000) - Decimal(expected) + Decimal("0.01"))
