"""RiskGate and capital with amounts in the base currency."""

from __future__ import annotations

import asyncio
from dataclasses import replace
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
    assert (refused.outcome, refused.gate_number) == ("rejected", 6)
    assert refused.rejection_reason == "concentration_limit, already used by other"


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


# ── The limit on one foreign currency, beside Gate 6 ─────────────────────────


def _limited(pct: float, equity: str | None = "10000") -> tuple[RiskGate, LiveRates]:
    """VUAG and VUKE are priced in pounds, and only VUAG holds US shares."""
    config = _config(max_currency_exposure_pct=pct, per_strategy_max_notional=100_000)
    london = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}
    config.execution.listings["VUAG"] = ListingConfig(**london, exposure="USD")
    config.execution.listings["VUKE"] = ListingConfig(**london)
    rates = LiveRates(
        "GBP",
        lambda symbol: config.execution.listing(symbol).currency,
        Source(NewestRate(Decimal("1.25"), datetime.now(UTC))),
    )
    asyncio.run(rates.start(Store()))
    return _gate(rates, config=config, equity=equity), rates


def _expect(result: GateResult, refused: bool, users: str = "") -> None:
    if refused:
        assert (result.outcome, result.gate_number, result.rejection_reason) == (
            "rejected",
            6,
            f"currency_exposure_limit{users}",
        )
    else:
        assert result.outcome == "accepted"


@pytest.mark.parametrize(("limit", "refused"), [(14.0, False), (13.99, True)])
def test_a_fund_in_pounds_that_holds_dollar_shares_counts_as_dollars(limit: float, refused: bool) -> None:
    """1,000 pounds of VUAG and 400 of AAPL are 14% of 10,000."""
    gate, rates = _limited(limit)
    _expect(_evaluate(gate, virtual_ledger=_ledger(rates, 10, "VUAG")), refused)


@pytest.mark.parametrize(("limit", "refused"), [(4.0, False), (3.99, True)])
def test_a_fund_that_holds_pound_shares_does_not_count(limit: float, refused: bool) -> None:
    gate, rates = _limited(limit)
    _expect(_evaluate(gate, virtual_ledger=_ledger(rates, 10, "VUKE")), refused)


@pytest.mark.parametrize(("limit", "refused"), [(5.0, False), (4.99, True)])
def test_an_entry_in_a_fund_that_holds_dollar_shares_is_limited(limit: float, refused: bool) -> None:
    """5 VUAG at 100 pounds are 5% of 10,000."""
    gate, rates = _limited(limit)
    _expect(_evaluate(gate, symbol="VUAG", virtual_ledger=VirtualLedger(rates)), refused)


def test_what_is_in_the_base_currency_is_never_limited() -> None:
    gate, rates = _limited(0.01)
    _expect(_evaluate(gate, symbol="VUKE", virtual_ledger=_ledger(rates, 10, "VUAG")), False)


@pytest.mark.parametrize(("limit", "refused"), [(6.0, False), (5.99, True)])
def test_a_short_position_offsets_a_long_one(limit: float, refused: bool) -> None:
    """1,000 pounds long in VUAG and 800 short in AAPL, then 400 more are bought: 600 are 6%."""
    gate, rates = _limited(limit)
    ledger = _ledger(rates, 10, "VUAG")
    ledger.on_fill(
        strategy_name="s",
        symbol="AAPL",
        fill_qty=Decimal(-10),
        fill_price=Decimal(100),
        perm_id=2,
        timestamp=datetime.now(UTC),
    )
    _expect(_evaluate(gate, symbol="MSFT", virtual_ledger=ledger), refused)


@pytest.mark.parametrize(("held", "limit", "refused"), [(10, 5.0, False), (1, 3.0, False), (1, 2.99, True)])
def test_a_short_entry_may_lower_the_net_exposure_but_not_turn_it_beyond_the_limit(
    held: int, limit: float, refused: bool
) -> None:
    """400 pounds sold short: 1,000 long become 600, still above 500 but lower. 100 long become 300 short."""
    gate, rates = _limited(limit)
    result = _evaluate(
        gate,
        symbol="MSFT",
        action="SELL",
        stop_loss_price=Decimal(105),
        take_profit_price=Decimal(90),
        virtual_ledger=_ledger(rates, held, "VUAG"),
    )
    _expect(result, refused)


@pytest.mark.parametrize(("limit", "refused"), [(12.0, False), (11.99, True)])
def test_working_entries_in_the_same_currency_count(limit: float, refused: bool) -> None:
    """10 working MSFT are 800 pounds and the order 400. The working VUKE are pounds."""
    gate, rates = _limited(limit)
    working = [_order("MSFT", strategy="other"), _order("VUKE", strategy="pounds")]
    result = _evaluate(gate, virtual_ledger=VirtualLedger(rates), working_orders=working)
    _expect(result, refused, ", already used by other")


def test_the_currency_limit_needs_the_equity() -> None:
    gate, rates = _limited(50.0, equity=None)
    result = _evaluate(gate, virtual_ledger=VirtualLedger(rates))
    assert (result.outcome, result.gate_number, result.rejection_reason) == ("rejected", 6, "equity_unknown")


def test_exits_pass_above_the_currency_limit() -> None:
    gate, rates = _limited(0.01)
    result = _evaluate(gate, action="SELL", is_exit_order=True, virtual_ledger=_ledger(rates, 10))
    assert (result.outcome, result.final_quantity) == ("accepted", Decimal(5))


def test_exposure_is_the_listing_currency_unless_the_holdings_say_otherwise() -> None:
    london = {"primary_exchange": "LSEETF", "currency": "GBP", "market": "LONDON"}
    assert ListingConfig().exposure_currency == "USD"
    assert ListingConfig(**london).exposure_currency == "GBP"
    assert ListingConfig(**london, exposure="USD").exposure_currency == "USD"
    for wrong in ("usd", "DOLLAR", ""):
        with pytest.raises(ValueError, match="exposure"):
            ListingConfig(**london, exposure=wrong)


@pytest.mark.parametrize("pct", [0.0, -1.0])
def test_a_currency_limit_of_nothing_is_not_a_setting(pct: float) -> None:
    with pytest.raises(ValueError, match="max_currency_exposure_pct"):
        _config(max_currency_exposure_pct=pct)


@pytest.mark.parametrize(("limit", "refused"), [(14.0, False), (13.99, True)])
def test_a_working_short_entry_does_not_add_to_the_exposure(limit: float, refused: bool) -> None:
    """1,000 pounds long, 800 waiting to be sold short and 400 to be bought: never more than 1,400 are long."""
    gate, rates = _limited(limit)
    waiting = replace(_order("MSFT", strategy="other"), action="SELL")
    _expect(_evaluate(gate, virtual_ledger=_ledger(rates, 10, "VUAG"), working_orders=[waiting]), refused)


# ── One fund of a group ──────────────────────────────────────────────────────


def _group_gate() -> tuple[RiskGate, LiveRates]:
    """CSPX and VUAG hold the same thing."""
    config = SystemConfig(
        execution=ExecutionConfig(
            listings={
                "CSPX": ListingConfig(primary_exchange="LSEETF", market="LONDON", group="SP500"),
                "VUAG": ListingConfig(primary_exchange="LSEETF", currency="GBP", market="LONDON", group="SP500"),
                "VUKE": ListingConfig(primary_exchange="LSEETF", currency="GBP", market="LONDON"),
            }
        ),
    )
    rates = _rates()
    return _gate(rates, config=config), rates


@pytest.mark.parametrize("held", [10, -10], ids=["long", "short"])
def test_a_second_fund_is_refused_while_the_first_is_held(held: int) -> None:
    gate, rates = _group_gate()
    result = _evaluate(gate, symbol="VUAG", virtual_ledger=_ledger(rates, held, "CSPX"))
    assert (result.outcome, result.gate_number, result.rejection_reason) == ("rejected", 6, "other_fund_of_the_group")


def test_a_second_fund_is_refused_while_an_entry_into_the_first_works() -> None:
    gate, rates = _group_gate()
    result = _evaluate(gate, symbol="VUAG", virtual_ledger=VirtualLedger(rates), working_orders=[_order("CSPX")])
    assert result.rejection_reason == "other_fund_of_the_group"


def test_a_refused_second_fund_names_the_strategy_with_the_first() -> None:
    gate, rates = _group_gate()
    orders = [_order("CSPX", strategy="other")]
    result = _evaluate(gate, symbol="VUAG", virtual_ledger=VirtualLedger(rates), working_orders=orders)
    assert result.rejection_reason == "other_fund_of_the_group, already used by other"


def test_the_other_side_of_a_currency_does_not_use_its_limit_up() -> None:
    """The short position makes room, so only the long one is named."""
    gate, rates = _limited(5.0)
    ledger = VirtualLedger(rates)
    for number, (name, symbol, shares) in enumerate((("long", "VUAG", 20), ("short", "AAPL", -10)), start=1):
        ledger.on_fill(
            strategy_name=name,
            symbol=symbol,
            fill_qty=Decimal(shares),
            fill_price=Decimal(100),
            perm_id=number,
            timestamp=datetime.now(UTC),
        )
    _expect(_evaluate(gate, symbol="MSFT", virtual_ledger=ledger), True, ", already used by long")


@pytest.mark.parametrize(
    ("symbol", "held"),
    [("CSPX", "CSPX"), ("VUKE", "CSPX"), ("CSPX", "VUKE"), ("VUAG", None)],
    ids=["the-same-fund", "without-a-group", "beside-one-without-a-group", "nothing-held"],
)
def test_other_entries_pass_the_group_check(symbol: str, held: str | None) -> None:
    gate, rates = _group_gate()
    ledger = VirtualLedger(rates) if held is None else _ledger(rates, 10, held)
    assert _evaluate(gate, symbol=symbol, virtual_ledger=ledger).outcome == "accepted"


def test_an_exit_passes_while_both_funds_are_held() -> None:
    gate, rates = _group_gate()
    ledger = _ledger(rates, 10, "CSPX")
    ledger.on_fill(
        strategy_name="s",
        symbol="VUAG",
        fill_qty=Decimal(10),
        fill_price=Decimal(100),
        perm_id=2,
        timestamp=datetime.now(UTC),
    )
    result = _evaluate(gate, symbol="VUAG", action="SELL", is_exit_order=True, virtual_ledger=ledger)
    assert result.outcome == "accepted"
